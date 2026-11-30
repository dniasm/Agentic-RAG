"""The Memory service's episode store uses a Qdrant server (Qdrant Cloud) when QDRANT_URL is set."""
from unittest import mock

from backend.config.settings import settings
from services.memory import vectors
from services.memory.vectors import EpisodeStore


def test_the_server_is_used_when_qdrant_url_is_set(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "qdrant_url", "https://example.qdrant.io:6333")
    monkeypatch.setattr(settings, "qdrant_api_key", "secret")
    with mock.patch.object(vectors, "QdrantClient") as client:
        client.return_value.collection_exists.return_value = True
        client.return_value.get_collection.return_value.config.params.vectors.size = settings.voyage_memory_dimensions
        EpisodeStore()
        client.assert_called_once_with(url="https://example.qdrant.io:6333", api_key="secret")
        indexed = {c.kwargs["field_name"] for c in client.return_value.create_payload_index.call_args_list}
        assert indexed == {"user_id", "conversation_id"}   # a server needs them for the filtered search and delete
        client.reset_mock()
        EpisodeStore(tmp_path / "explicit")                 # an explicit folder is always the embedded store
        client.assert_called_once_with(path=str(tmp_path / "explicit"))


def test_memory_and_document_collections_are_different():
    assert settings.voyage_memory_collection != settings.collection_name
