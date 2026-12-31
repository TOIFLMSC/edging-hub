"""Map fixed SDK operation names to the shared diagnostic meter vocabulary."""
from .diagnostic_metrics import diagnostic_metric as _record


_OPERATIONS = {
    "GetPeerDialogs": "get_peer_dialogs",
    "GetMessages": "get_messages",
    "GetHistory": "get_history",
    "GetForumTopics": "get_forum_topics",
    "GetForumTopicsByID": "topic",
    "DownloadMedia": "download_media",
}
_OUTCOMES = {"shared": "coalesced", "cache_hit": "hit", "wait": "local_wait"}


def diagnostic_metric(component: str, operation: str, outcome: str, elapsed_ms: float = 0, value: float = 0):
    _record(component, _OPERATIONS.get(operation, operation), _OUTCOMES.get(outcome, outcome), elapsed_ms, value)
