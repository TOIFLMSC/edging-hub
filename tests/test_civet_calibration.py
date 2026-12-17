import asyncio

import pytest

from edging_hub.civet.calibration import Calibration, CompareRequest, ProfileDraft, Setup, score
from edging_hub.civet.detectors import SECOND, Parameters
from edging_hub.civet.late import late_review
from edging_hub.civet.recordings import CivetRecordings


def trace(phase='edge_ready', mark='confirm_edge'):
    return [
        {'kind':'game_state','received_ns':1_000_000_000,'phase':phase,'episode_id':'a'},
        {'kind':'pressure','received_ns':1_050_000_000,'local_seq':1,'generation':1,'quality':'fresh','pressure_kpa':10},
        {'kind':'pressure','received_ns':1_150_000_000,'local_seq':2,'generation':1,'quality':'fresh','pressure_kpa':10.8},
        {'kind':'manual','received_ns':1_400_000_000,'phase':phase,'action':mark,'accepted':True,
         'input_clock':{'at':1.35,'uncertainty_ms':10},'quality':'streaming','episode_id':'a'},
        {'kind':'game_state','received_ns':1_410_000_000,'phase':'edge_hold','episode_id':'a'},
    ]


def test_replay_uses_same_timestamp_for_both_detectors_and_excludes_other_purposes():
    p = Parameters(baseline_kpa=10)
    report = score(trace(), p, 'edge')
    assert report['fast']['timely'] == 1 and report['fast']['median_lead_ms'] == 200
    assert report['peaks']['miss'] == 1
    assert score(trace(), p, 'early')['fast']['timely'] == 0
    assert score(trace('play','E'), p, 'early')['fast']['timely'] == 1
    gap = {'kind':'gap','received_ns':1_300_000_000}
    failed = score(trace()[:3]+[gap]+trace()[3:],p,'edge')['fast']
    assert failed['unassessable'] == 1 and failed['timely'] == 0


@pytest.mark.parametrize('manual_at,expected',[(8.1,'timely'),(7.5,'miss')])
def test_local_replay_scores_only_decisions_before_confirmation(manual_at,expected):
    rows=[dict(kind='game_state',received_ns=0,phase='countdown')]
    for i in range(84):
        if i==68:
            rows.append(dict(kind='game_state',received_ns=i*100_000_000,phase='edge_ready'))
        if i==round(manual_at*10):
            rows.append(dict(kind='manual',received_ns=i*100_000_000,phase='edge_ready',
                             action='confirm_edge',accepted=True,quality='streaming',baseline_matches=True,
                             input_clock=dict(at=manual_at,uncertainty_ms=15)))
            rows.append(dict(kind='game_state',received_ns=i*100_000_000,phase='edge_hold'))
        rows.append(dict(kind='pressure',received_ns=i*100_000_000,local_seq=i,generation=1,quality='fresh',
                         pressure_kpa=27+(.24 if i>=72 else 0)))
    result=score(rows,Parameters(baseline_kpa=10),'edge')['local']
    assert result['pairs'][0]['status']==expected


def test_local_profile_is_scoped_to_edge():
    with pytest.raises(ValueError,match='подтверждения Edge'):
        ProfileDraft(setup=Setup(name='fixture'),parameters=Parameters(baseline_kpa=10),
                     purpose='early',algorithm='local')


@pytest.mark.parametrize('points',[1,60])
def test_local_interference_counts_only_after_background_is_ready(points):
    rows=[dict(kind='game_state',received_ns=0,phase='edge_ready',edge_context='edge'),
          dict(kind='gap',received_ns=SECOND)]
    for i in range(points):
        rows.append(dict(kind='pressure',received_ns=SECOND+(i+1)*100_000_000,
                         local_seq=i,generation=2,quality='fresh',baseline_matches=True,pressure_kpa=10))
    rows.append(dict(kind='calibration_marker',received_ns=rows[-1]['received_ns']+10_000_000,
                     **{'class':'movement'}))
    results=score(rows,Parameters(baseline_kpa=10),'edge')
    assert results['fast']['interference_contexts']==['edge']
    assert results['local']['interference_contexts']==(['edge'] if points==60 else [])


def test_profile_persistence_and_synthetic_data_cannot_grant_automatic_control(tmp_path):
    async def scenario():
        records = CivetRecordings(tmp_path/'civet.sqlite3')
        await records.open()
        calibrator = Calibration(records)
        await calibrator.open()
        config = await calibrator.save(ProfileDraft(setup=Setup(name='fixture'),parameters=Parameters(baseline_kpa=10)),
                                       device='fake',source='simulator',sample_quality=None)
        games = ('a','b','c')
        for game in games:
            records.begin(game,'service','simulator',0)
            records.append({'kind':'context','received_ns':0,'blind':True,'profile_revision':config['id'],'device':'fake'})
            for row in trace():
                records.append(row)
            records.finish(game,2_000_000_000,'player_stopped')
        with pytest.raises(ValueError):
            await calibrator.audit(CompareRequest(profile_id=config['id'],train=['a'],control=['a']))
        report = await calibrator.audit(CompareRequest(profile_id=config['id'],control=list(games)))
        assert report['roles']['control'][0]['result']['fast']['timely'] == 1
        assert report['qualified'] is False
        assert (await calibrator.activate(config['id'],report['id']))['audit'] is None
        reopened = Calibration(records)
        await reopened.open()
        assert reopened.active['edge']['id'] == config['id']
        assert await reopened.erase('b')
        assert await records.export('b') is None
        with pytest.raises(ValueError):
            await reopened.activate(config['id'],report['id'])
    asyncio.run(scenario())


def test_first_candidate_and_false_feedback_are_counted():
    p = Parameters(baseline_kpa=10,recovery_ms=0)
    rows = trace()[:3]
    for i,t in enumerate((1.25,10.,10.2)):
        rows.append({'kind':'pressure','received_ns':round(t*1e9),'local_seq':4+i,'generation':1,
                     'quality':'fresh','pressure_kpa':10.9 if t==10.2 else 10})
    rows.append(trace()[3] | {'received_ns':11_025_000_000,'input_clock':{'at':11,'uncertainty_ms':20}})
    results = score(rows,p,'edge')['fast']
    assert results['timely']==0 and results['pairs'][0]['reason']=='premature'
    no_manual = trace()[:3]
    assert score(no_manual,p,'edge')['fast']['false']==0
    no_manual.extend([
        {'kind':'candidate','id':'too_soon','received_ns':1_150_000_000},
        {'kind':'false_edge','candidate_id':'too_soon','received_ns':1_300_000_000},
    ])
    assert score(no_manual,p,'edge')['fast']['false']==1


def test_late_review_is_diagnostic_and_classifies_by_original_phase():
    p = Parameters(baseline_kpa=10)
    rows = [{'kind':'game_state','phase':'edge_hold','episode_id':'first'}]
    for i in range(10):
        rows.append({'kind':'pressure','received_ns':(100+i*100)*1_000_000,'generation':1,
                     'quality':'fresh','pressure_kpa':11})
    result = late_review(rows,p)
    assert result['hypotheses'] == [
        {'kind':'sustained','phase':'edge_hold','episode_id':'first',
         'onset_interval_ns':[100_000_000,200_000_000],'decision_ns':800_000_000}
    ]
    assert late_review(rows[:4]+[{'kind':'gap'}]+rows[4:],p)['hypotheses'] == []


@pytest.mark.parametrize('covered',[True,False,'gap'])
def test_admission_records_only_contexts_assessed_in_blind_control(tmp_path,covered):
    async def scenario():
        records = CivetRecordings(tmp_path/'civet.sqlite3')
        await records.open()
        calibrator = Calibration(records)
        await calibrator.open()
        profile = await calibrator.save(
            ProfileDraft(setup=Setup(name='fixture'),parameters=Parameters(baseline_kpa=10)),
            device='a',source='bluetooth',sample_quality={'sample_count':200}
        )
        for game in ('a','b','c'):
            records.begin(game,'service','bluetooth',0)
            records.append({'kind':'context','received_ns':0,'blind':True,'with_handy':False,
                            'profile_revision':profile['id'],'device':'a'})
            for i in range(4):
                for row in trace():
                    point = row | {'received_ns':row['received_ns']+i*3_000_000_000}
                    if row['kind']=='game_state':
                        point['edge_context']='edge'
                    if row['kind']=='manual':
                        point.update(input_clock={'at':row['input_clock']['at']+i*3,'uncertainty_ms':10},
                                     baseline_matches=True)
                    records.append(point)
            if covered:
                records.append({'kind':'game_state','received_ns':11_900_000_000,'phase':'edge_ready',
                                'edge_context':'edge'})
                records.append({'kind':'pressure','received_ns':11_990_000_000,'local_seq':50,'generation':1,
                                'quality':'fresh','pressure_kpa':10,'baseline_matches':True})
                if covered=='gap':
                    records.append({'kind':'gap','received_ns':11_995_000_000,'reason':'disconnect'})
            records.append({'kind':'calibration_marker','received_ns':12_000_000_000,'class':'movement'})
            records.finish(game,13_000_000_000,'player_stopped')
        result = await calibrator.audit(CompareRequest(profile_id=profile['id'],control=['a','b','c']))
        if covered is not True:
            assert not result['qualified'] and not result['contexts']
            return
        assert result['qualified'] and result['contexts']==['edge']
        assert calibrator.audited_contexts[result['id']]=={'edge'}
        assert 'final-full' not in calibrator.audited_contexts[result['id']]
    asyncio.run(scenario())
