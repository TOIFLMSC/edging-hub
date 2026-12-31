"""Personal profiles and session-disjoint replay. Admission uses blind hardware records only."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from math import isfinite
from statistics import median, quantiles
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .detectors import ALGORITHMS, SECOND, Algorithm, DetectorPair, Parameters
from .late import late_review
from .recordings import decode_recording, encode
from .stream import Sample

Purpose = Literal["edge", "early"]
PHASES = {"edge": "edge_ready", "early": "play"}
VERSION = 1


class Setup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=80)
    probe: str = Field(default="", max_length=100)
    dimensions: str = Field(default="", max_length=80)
    posture: str = Field(default="", max_length=80)
    pumps: int | None = Field(default=None, ge=0, le=99)
    with_handy: bool = False


class ProfileDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    setup: Setup
    parameters: Parameters
    algorithm: Algorithm = "fast"
    purpose: Purpose = "edge"

    @model_validator(mode="after")
    def local_edge_only(self):
        if self.algorithm == "local" and self.purpose != "edge":
            raise ValueError("Локальный фон доступен для подтверждения Edge")
        return self


class CompareRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=64)
    train: list[str] = Field(default_factory=list, max_length=30)
    compare: list[str] = Field(default_factory=list, max_length=30)
    control: list[str] = Field(default_factory=list, max_length=30)


def reference(samples):
    values = [point["pressure_kpa"] for point in samples]
    center = median(values)
    low, *_, high = quantiles(values, n=20, method="inclusive")
    midpoint = len(values) // 2
    return {
        "baseline_kpa": round(center, 3),
        "noise_kpa": round(max(.01, 1.4826 * median(abs(v - center) for v in values)), 3),
        "noise_span_kpa": round(high - low, 3),
        "drift_kpa": round(median(values[midpoint:]) - median(values[:midpoint]), 3),
        "sample_count": len(values),
        "duration_s": round((samples[-1]["received_ns"] - samples[0]["received_ns"]) / SECOND, 2),
    }


def replay(rows, configuration, purpose):
    detector = DetectorPair(configuration)
    eligible = PHASES[purpose]
    phase = None
    interval = 0
    candidates, marks, boundaries, noise = [], [], {}, []
    last_fresh = None
    covered_ns = 0
    open_interval = None
    reference_episodes = {}
    live_candidates = {}
    last_baseline_fresh = None
    covered_artifacts = {algorithm:set() for algorithm in ALGORITHMS}
    for row in rows:
        kind = row["kind"]
        now = row.get("received_ns")
        if kind == "game_state":
            next_phase = row["phase"]
            if next_phase != phase:
                if phase == eligible:
                    boundaries[interval]["end_ns"] = now
                phase = next_phase
                detector.reset(clear_local=False)
                detector.phase_changed(phase)
                last_fresh = None
                last_baseline_fresh = None
                if phase == eligible:
                    interval += 1
                    open_interval = interval
                    boundaries[interval] = {"start_ns": now, "end_ns": None, "gap": False,
                                            "context":row.get("edge_context")}
        elif kind == "gap":
            detector.reset()
            last_fresh = None
            last_baseline_fresh = None
            if phase == eligible:
                boundaries[interval]["gap"] = True
        elif kind == "refill_recovered":
            detector.rebase(row["baseline_kpa"])
        elif kind == "pressure":
            pose = Sample(now, row["local_seq"], row["generation"], row["pressure_kpa"], row["quality"])
            decisions = detector.update(pose, phase=phase, window=interval)
            if phase != eligible or pose.quality != "fresh":
                last_baseline_fresh = None
                continue
            last_baseline_fresh = now if row.get("baseline_matches") is True else None
            if last_fresh is not None and now-last_fresh < 500_000_000:
                covered_ns += now-last_fresh
            last_fresh = now
            candidates.extend(asdict(item) | {"interval": interval} for item in decisions)
        elif kind == "manual" and row.get("accepted") and row.get("phase") == eligible:
            if (purpose == "edge" and row["action"] not in {"confirm_edge", "E"}) or (
                purpose == "early" and row["action"] != "E"
            ):
                continue
            clock = row.get("input_clock")
            input_at = round(clock["at"] * SECOND) if clock and isfinite(clock["at"]) else None
            uncertainty = round(clock["uncertainty_ms"] * 1_000_000) if clock else None
            mark = {"at_ns": input_at or now, "interval": open_interval, "episode_id": row.get("episode_id"),
                    "uncertainty_ns": uncertainty, "quality": row.get("quality"),
                    "baseline_matches":row.get("baseline_matches")}
            if mark["episode_id"]:
                reference_episodes[mark["episode_id"]] = mark
            marks.append(mark)
        elif kind == "outcome_annotation" and row.get("episode_id") in reference_episodes:
            # Outcome labels annotate a separate endpoint. They never turn planned Edge into an auto-label.
            reference_episodes[row["episode_id"]]["actual_outcome"] = row.get("outcome")
        elif kind == "calibration_marker" and row.get("class") != "rest":
            noise.append((now-1_000_000_000, now+1_000_000_000))
            if phase == eligible and last_baseline_fresh is not None and 0 <= now-last_baseline_fresh < 500_000_000:
                context = boundaries[interval]["context"]
                for algorithm, covered in covered_artifacts.items():
                    if algorithm != "local" or detector.local.ready:
                        covered.add(context)
        elif kind == "candidate":
            live_candidates[row["id"]] = row
        elif kind == "false_edge" and row.get("candidate_id") in live_candidates:
            marked_at = live_candidates[row["candidate_id"]]["received_ns"]
            noise.append((marked_at-500_000_000,marked_at+500_000_000))
    uncertainty_limit = 500_000_000
    return candidates, marks, boundaries, noise, covered_ns, uncertainty_limit, covered_artifacts


def score(rows, configuration, purpose, *, require_baseline=False):
    candidates, marks, windows, noise, covered_ns, uncertainty_limit, artifacts = replay(rows, configuration, purpose)

    def an_artifact(at):
        return any(begin <= at <= end for begin, end in noise)

    report = {}
    for algorithm in ALGORITHMS:
        if purpose == "early" and algorithm == "local":
            continue
        eligible = [c for c in candidates if c["algorithm"] == algorithm]
        pairs, used = [], set()
        examined = set()
        for mark in sorted(marks, key=lambda x: x["at_ns"]):
            window = windows.get(mark["interval"])
            uncertainty = mark["uncertainty_ns"]
            if (window is None or window["gap"] or mark["quality"] != "streaming"
                    or require_baseline and mark["baseline_matches"] is not True
                    or uncertainty is None or uncertainty > uncertainty_limit
                    or mark["at_ns"] < window["start_ns"]-uncertainty):
                pairs.append(mark | {"status": "unassessable"})
                continue
            mark = mark | {"context":window["context"]}
            examined.add(mark["interval"])
            lower = max(window["start_ns"], mark["at_ns"]-5*SECOND)
            upper = mark["at_ns"] + (SECOND if purpose == "early" else 0)
            if purpose == "edge":
                # The first actionable output would already have closed this game window.
                hits = [(i,c) for i,c in enumerate(eligible) if c["interval"] == mark["interval"]
                        and c["at_ns"] <= upper][:1]
                if hits and (hits[0][1]["at_ns"] < lower or an_artifact(hits[0][1]["at_ns"])):
                    pairs.append(mark | {"status":"miss","reason":"premature"})
                    continue
            else:
                hits = [(i,c) for i,c in enumerate(eligible) if i not in used and c["interval"] == mark["interval"]
                        and lower <= c["at_ns"] <= upper and not an_artifact(c["at_ns"])]
            hits = [(i,c) for i,c in hits if i not in used]
            if not hits:
                pairs.append(mark | {"status": "miss"})
                continue
            i, hit = hits[0]
            used.add(i)
            lead = mark["at_ns"] - hit["at_ns"]
            pairs.append(mark | {"status": "timely" if lead > uncertainty else "late", "lead_ms": lead/1e6,
                                "decision_ns": hit["at_ns"]})
        false = [c for i,c in enumerate(eligible) if i not in used and (
            purpose == "early" or an_artifact(c["at_ns"]) or c["interval"] in examined
        )]
        leads = [pair["lead_ms"] for pair in pairs if "lead_ms" in pair]
        contexts = {}
        for pair in pairs:
            context = pair.get("context")
            if context:
                stats = contexts.setdefault(context,dict(tested=0,timely=0,false=0))
                stats["tested"] += 1
                stats["timely"] += pair["status"] == "timely"
        for item in false:
            context = windows[item["interval"]]["context"]
            if context:
                contexts.setdefault(context,dict(tested=0,timely=0,false=0))["false"] += 1
        report[algorithm] = {"pairs": pairs, "decisions": eligible, "false": len(false),
                             "unscored": len(eligible)-len(used)-len(false),
                             "median_lead_ms": median(leads) if leads else None,
                             "valid_seconds": covered_ns/SECOND,
                             "contexts":contexts,
                             "interference_contexts":sorted(context for context in artifacts[algorithm] if context),
                             **{s:sum(pair["status"] == s for pair in pairs)
                                for s in ("timely","late","miss","unassessable")}}
    return report


def preview(rows):
    trace = [(row["received_ns"],row["pressure_kpa"]) for row in rows if row["kind"] == "pressure"]
    stride = max(1,len(trace)//750)
    return trace[::stride]


def suggest(rows, parameters, purpose, base_algorithm):
    base = score(rows, parameters, purpose)
    old = base[base_algorithm]
    marks = old["timely"] + old["miss"] + old["late"]
    if not marks or base_algorithm == "local":
        return base,None
    best = None
    for field, minimum in (("threshold_kpa",parameters.release_kpa+.01),("peak_sum_kpa",.05)):
        for change in (-.10,.10):
            value = min(60,max(minimum, getattr(parameters,field)+change))
            options = parameters.model_copy(update={field:value})
            results = score(rows,options,purpose)
            name = "fast" if field == "threshold_kpa" else "peaks"
            metric = results[name]
            if metric["timely"] > old["timely"] and metric["false"] <= old["false"]:
                if best is None or metric["timely"] > best[2]["timely"]:
                    best = (options,name,metric)
    return base,best


class Calibration:
    def __init__(self, log):
        self.log = log
        self.active = {}
        self.motion_clearances = set()
        self.valid_audits = set()
        self.audited_contexts = {}
        self.pending = set()
        self.processing = None
        self.error = None
        self.lock = asyncio.Lock()

    def _db(self):
        return self.log._connect()

    def _open(self):
        with closing(self._db()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS civet_profile (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS civet_audit (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS civet_active (
                    purpose TEXT PRIMARY KEY, profile TEXT NOT NULL, audit TEXT
                );
                CREATE TABLE IF NOT EXISTS civet_recommendation (
                    game TEXT PRIMARY KEY, data TEXT NOT NULL
                );
            """)
            active = {row["purpose"]:json.loads(row["data"]) | {"audit":row["audit"]}
                      for row in db.execute("SELECT a.*,p.data FROM civet_active a JOIN civet_profile p ON a.profile=p.id")}
            valid = {row["id"]:frozenset(json.loads(row["data"]).get("contexts",())) for row in db.execute(
                "SELECT id,data FROM civet_audit WHERE json_extract(data,'$.qualified') = 1"
            )}
            return active, set(valid), valid

    async def open(self):
        try:
            self.active,self.valid_audits,self.audited_contexts = await asyncio.to_thread(self._open)
        except (OSError, sqlite3.Error):
            self.error = "Хранилище профилей Civet недоступно"

    def _put(self, table, value):
        with closing(self._db()) as db, db:
            db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (value["id"], encode(value), time()))

    def _fetch(self, table, identifier):
        with closing(self._db()) as db:
            row = db.execute(f"SELECT data FROM {table} WHERE id=?", (identifier,)).fetchone()
            return json.loads(row["data"]) if row else None

    async def list_profiles(self):
        def read():
            with closing(self._db()) as db:
                return [json.loads(row["data"]) for row in db.execute(
                    "SELECT data FROM civet_profile ORDER BY created DESC"
                )]
        return await asyncio.to_thread(read)

    async def save(self, draft: ProfileDraft, *, device, source, sample_quality):
        item = {"id": str(uuid4()), **draft.model_dump(), "device": device, "source": source,
                "reference": sample_quality, "version": VERSION}
        await asyncio.to_thread(self._put, "civet_profile", item)
        return item

    async def profile(self, identifier):
        item = await asyncio.to_thread(self._fetch, "civet_profile", identifier)
        if item is None:
            raise KeyError("Профиль Civet не найден")
        return item

    async def audit(self, request: CompareRequest):
        async with self.lock:
            return await self._audit(request)

    async def _audit(self, request: CompareRequest):
        roles = ("train", "compare", "control")
        all_ids = [id for role in roles for id in getattr(request,role)]
        if len(set(all_ids)) != len(all_ids) or not all_ids:
            raise ValueError("Для каждой роли выберите отдельные полные сессии")
        item = await self.profile(request.profile_id)
        def prior_data():
            with closing(self._db()) as db:
                return {row["game_id"] for saved in db.execute("SELECT data FROM civet_audit")
                        for role,group in json.loads(saved["data"])["roles"].items() if role in {"train","compare"}
                        for row in group}
        already_viewed = await asyncio.to_thread(prior_data)
        p = Parameters.model_validate(item["parameters"])
        outcome = {"id":str(uuid4()),"profile_id":item["id"],"purpose":item["purpose"],"roles":{},
                   "qualified":False,"contexts":[],"version":VERSION}
        for role in roles:
            data = []
            for game in getattr(request,role):
                raw = await self.log.export(game)
                if raw is None:
                    raise KeyError("Запись Civet не найдена")
                meta, rows = decode_recording(raw)
                if meta["status"] == "open":
                    raise ValueError("Завершите сессию перед сравнением")
                context = next((r for r in rows if r["kind"] == "context"), {})
                result, late = await asyncio.gather(asyncio.to_thread(score,rows,p,item["purpose"]),
                                                    asyncio.to_thread(late_review,rows,p))
                control = (await asyncio.to_thread(score,rows,p,item["purpose"],require_baseline=True)
                           if role == "control" else None)
                devices = {event.get("device") for event in rows if event["kind"] == "reporting_enabled"}
                data.append({"game_id":game,"metadata":meta,"context":context,
                             "single_device":not devices or devices == {item["device"]},
                             "result":result,"preview":preview(rows),"late":late,"control":control})
            outcome["roles"][role] = data
        if (item["purpose"] == "edge" and item["source"] == "bluetooth"
                and item["reference"] is not None and not item["setup"]["with_handy"]):
            checked = [
                row for row in outcome["roles"]["control"]
                if row["metadata"]["source"] == "bluetooth" and row["metadata"]["mode"] == "service"
                and row["metadata"]["status"] == "complete" and row["context"].get("blind")
                and row["context"].get("with_handy") is False
                and row["context"].get("profile_revision") == item["id"]
                and row["context"].get("device") == item["device"]
                and row["single_device"]
                and row["game_id"] not in already_viewed
            ]
            data = [row["control"][item["algorithm"]] for row in checked]
            timely = sum(row["timely"] for row in data)
            tested = sum(row["timely"]+row["miss"]+row["late"] for row in data)
            false = sum(row["false"] for row in data)
            covered = {}
            for report in data:
                for context, counts in report["contexts"].items():
                    totals = covered.setdefault(context,dict(tested=0,timely=0,false=0))
                    for name in totals:
                        totals[name] += counts[name]
            interference = {name for report in data for name in report["interference_contexts"]}
            contexts = sorted(name for name, group in covered.items() if group["tested"] and name in interference
                              and group["timely"]/group["tested"] >= .90 and group["false"]/group["tested"] <= .10)
            outcome["qualified"] = bool(contexts) and sum(
                bool(row["timely"]+row["miss"]+row["late"]) for row in data
            ) >= 3 and tested >= 10 and timely/tested >= .90 and false/tested <= .10
            outcome["contexts"] = contexts if outcome["qualified"] else []
        await asyncio.to_thread(self._put,"civet_audit",outcome)
        if outcome["qualified"]:
            self.valid_audits.add(outcome["id"])
            self.audited_contexts[outcome["id"]] = frozenset(outcome["contexts"])
        return outcome

    async def activate(self, profile_id, audit_id=None):
        async with self.lock:
            item = await self.profile(profile_id)
            audit = await asyncio.to_thread(self._fetch,"civet_audit",audit_id) if audit_id else None
            if audit_id and (audit is None or audit["profile_id"] != profile_id):
                raise ValueError("Отчёт относится к другой ревизии")
            def write():
                with closing(self._db()) as db, db:
                    db.execute("INSERT INTO civet_active VALUES (?,?,?) ON CONFLICT(purpose) DO "
                               "UPDATE SET profile=excluded.profile,audit=excluded.audit",
                               (item["purpose"],profile_id,audit_id if audit and audit["qualified"] else None))
            await asyncio.to_thread(write)
            self.active[item["purpose"]] = item | {"audit": audit_id if audit and audit["qualified"] else None}
            return self.active[item["purpose"]]

    async def recommendation(self, game):
        if game in self.pending or game == self.processing:
            return {"status":"pending"}
        def read():
            with closing(self._db()) as db:
                row = db.execute("SELECT data FROM civet_recommendation WHERE game=?", (game,)).fetchone()
                return json.loads(row["data"]) if row else None
        return await asyncio.to_thread(read)

    async def process(self):
        async with self.lock:
            await self._process()

    async def erase(self, game):
        async with self.lock:
            removed = await self.log.delete(game,self.invalidate_rows)
            if removed:
                self.pending.discard(game)
                self.active,self.valid_audits,self.audited_contexts = await asyncio.to_thread(self._open)
            return removed

    def invalidate_rows(self, db, game):
        audits = [row["id"] for row in db.execute("SELECT id,data FROM civet_audit")
                  if any(item["game_id"] == game for group in json.loads(row["data"])["roles"].values()
                         for item in group)]
        db.executemany("UPDATE civet_active SET audit=NULL WHERE audit=?", ((id,) for id in audits))
        db.executemany("DELETE FROM civet_audit WHERE id=?", ((id,) for id in audits))
        dependents = [row["game"] for row in db.execute("SELECT game,data FROM civet_recommendation")
                      if row["game"] == game or game in json.loads(row["data"]).get("validation_ids", ())]
        db.executemany("DELETE FROM civet_recommendation WHERE game=?", ((item,) for item in dependents))

    async def annotate(self, game, episode, outcome, onset):
        async with self.lock:
            updated = await self.log.annotate(game,episode,outcome,onset,self.invalidate_rows)
            if updated:
                self.active,self.valid_audits,self.audited_contexts = await asyncio.to_thread(self._open)
            return updated

    async def _process(self):
        if not self.pending:
            return
        game = self.pending.pop()
        self.processing = game
        try:
            payload = await self.log.export(game)
            if payload is None:
                return
            meta, rows = decode_recording(payload)
            context = next((r for r in rows if r["kind"] == "context"), {})
            current = await self.profile(context["profile_revision"]) if context.get("profile_revision") else None
            report = {"game_id":game,"status":"insufficient","reason":"Нужен профиль и пригодная ручная разметка"}
            if current is not None:
                metrics, suggestion = await asyncio.to_thread(
                    suggest,rows,Parameters.model_validate(current["parameters"]),current["purpose"],current["algorithm"]
                )
                marks = sum(metrics[current["algorithm"]][kind] for kind in ("timely","miss","late"))
                if marks:
                    report = {"game_id":game,"status":"compared","metrics":metrics,"profile_id":current["id"],
                              "reason":"Для изменения допуска нужна отдельная контрольная выборка"}
                    if suggestion is not None:
                        parameters, algorithm, candidate = suggestion
                        checked = await self._validate_suggestion(game,current,parameters,algorithm)
                        if checked:
                            profile = await self.save(
                                ProfileDraft(setup=Setup.model_validate(current["setup"]),parameters=parameters,
                                             purpose=current["purpose"],algorithm=algorithm),
                                device=current["device"],source=current["source"],sample_quality=current["reference"]
                            )
                            report.update(proposed_id=profile["id"],proposed=parameters.model_dump(),
                                          current=current["parameters"],candidate=candidate,algorithm=algorithm,
                                          validation_ids=checked,
                                          reason="Параметры лучше на отдельных записях сравнения. Новый допуск проверяется отдельно.")
                        else:
                            report["reason"] = "Предложение не подтверждено на отдельных записях сравнения"
            def write():
                with closing(self._db()) as db, db:
                    db.execute("INSERT OR IGNORE INTO civet_recommendation VALUES (?,?)", (game,encode(report)))
            if meta["status"] != "open":
                await asyncio.to_thread(write)
        except (OSError, sqlite3.Error, KeyError, ValueError):
            self.error = "Не удалось пересчитать запись Civet"
        finally:
            self.processing = None

    async def _validate_suggestion(self, game, revision, parameters, algorithm):
        def history():
            with closing(self._db()) as db:
                return [item["game_id"] for row in db.execute(
                    "SELECT data FROM civet_audit WHERE json_extract(data,'$.profile_id')=?", (revision["id"],)
                ) for item in json.loads(row["data"])["roles"]["compare"]]

        recorded = await asyncio.to_thread(history)
        old_parameters = Parameters.model_validate(revision["parameters"])
        ids = []
        improved = False
        for other in dict.fromkeys(recorded):
            if other == game:
                continue
            raw = await self.log.export(other)
            if raw is None:
                continue
            metadata, rows = decode_recording(raw)
            context = next((row for row in rows if row["kind"] == "context"),{})
            if (metadata["status"] != "complete" or context.get("device") != revision["device"]
                    or context.get("with_handy") != revision["setup"]["with_handy"]):
                continue
            before = (await asyncio.to_thread(score,rows,old_parameters,revision["purpose"]))[revision["algorithm"]]
            after = (await asyncio.to_thread(score,rows,parameters,revision["purpose"]))[algorithm]
            if after["timely"] < before["timely"] or after["false"] > before["false"]:
                return []
            ids.append(other)
            improved |= after["timely"] > before["timely"]
        return ids if improved else []
