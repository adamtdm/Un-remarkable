"""End-to-end sync engine tests using an in-memory mock reMarkable cloud."""

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from rmcompanion.cloud.auth import AuthManager, AuthTokens
from rmcompanion.cloud.client import RMCloudClient
from rmcompanion.cloud.index import (
    Entry,
    compute_doc_index_hash,
    compute_root_hash,
    format_index,
)
from rmcompanion.config import Settings
from rmcompanion.index.text_indexer import TextIndexer
from rmcompanion.store.blob_store import BlobStore
from rmcompanion.store.db import Database
from rmcompanion.sync.engine import SyncEngine

SAMPLE_RM = Path(__file__).parent / "fixtures" / "rm" / "Bold_Heading_Bullet_Normal.rm"


class MockCloudTransport(httpx.AsyncBaseTransport):
    """Mock HTTP transport returning realistic reMarkable sync responses."""

    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self.root_hash = ""
        self.generation = 1
        self.schema_version = "4"

    def put_blob(self, data: bytes) -> str:
        h = hashlib.sha256(data).hexdigest()
        self.blobs[h] = data
        return h

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)

        # 1. Root index endpoint
        if "/sync/v4/root" in url_str:
            return httpx.Response(
                200,
                json={
                    "hash": self.root_hash,
                    "generation": self.generation,
                    "schemaVersion": int(self.schema_version),
                },
            )

        # Uploads: blobs and root updates (used by push_local_notebook & remote moves)
        if request.method == "PUT" and "/sync/v3/files/" in url_str:
            blob_hash = url_str.split("/sync/v3/files/")[-1].split("?")[0]
            self.blobs[blob_hash] = request.content
            return httpx.Response(200)
        if request.method == "PUT" and "/sync/v3/root" in url_str:
            body = json.loads(request.content)
            self.root_hash = body["hash"]
            self.generation += 1
            return httpx.Response(200, json={"generation": self.generation})

        # 2. File blob download endpoint
        if "/sync/v3/files/" in url_str:
            blob_hash = url_str.split("/sync/v3/files/")[-1].split("?")[0]
            if blob_hash in self.blobs:
                return httpx.Response(200, content=self.blobs[blob_hash])
            return httpx.Response(404, text=f"Blob {blob_hash} not found")

        # 3. User token endpoint
        if "/token/json/2/user/new" in url_str:
            return httpx.Response(200, text="mock_user_token.payload.signature")

        return httpx.Response(404, text="Unknown mock endpoint")


@pytest.fixture
def mock_cloud():
    cloud = MockCloudTransport()

    # Create a test document
    doc_id = "test-doc-uuid"

    metadata_bytes = json.dumps({
        "visibleName": "Quarterly Plan",
        "type": "DocumentType",
        "parent": "",
        "lastModified": "1730000000000",
        "pinned": True,
    }).encode("utf-8")
    meta_hash = cloud.put_blob(metadata_bytes)

    rm_bytes = SAMPLE_RM.read_bytes() if SAMPLE_RM.exists() else b"\x00" * 32
    rm_hash = cloud.put_blob(rm_bytes)

    content_bytes = json.dumps({
        "fileType": "notebook",
        "cPages": {
            "pages": [{"id": "page-1", "idx": {"value": "0001"}}]
        },
    }).encode("utf-8")
    content_hash = cloud.put_blob(content_bytes)

    # Document index entries (schema 3)
    doc_entries = [
        Entry(hash=content_hash, type="0", doc_id=f"{doc_id}.content", subfiles=0, size=len(content_bytes)),
        Entry(hash=meta_hash, type="0", doc_id=f"{doc_id}.metadata", subfiles=0, size=len(metadata_bytes)),
        Entry(hash=rm_hash, type="0", doc_id=f"{doc_id}/page-1.rm", subfiles=0, size=len(rm_bytes)),
    ]
    doc_index_text = format_index(doc_entries, schema="3")
    doc_index_hash = compute_doc_index_hash(doc_entries)
    cloud.blobs[doc_index_hash] = doc_index_text.encode("utf-8")

    # Root index entries (schema 4)
    root_entries = [
        Entry(hash=doc_index_hash, type="80000000", doc_id=doc_id, subfiles=1, size=len(doc_index_text)),
    ]
    root_text = format_index(root_entries, schema="4")
    root_hash = compute_root_hash(root_text)
    cloud.blobs[root_hash] = root_text.encode("utf-8")
    cloud.root_hash = root_hash

    return cloud


@pytest.mark.asyncio
async def test_full_sync_cycle(tmp_path, mock_cloud):
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)

    # Pre-configure auth tokens
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="mock_dev_token", user_token="mock_user_token")

    http_client = httpx.AsyncClient(transport=mock_cloud)
    client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    text_indexer = TextIndexer(db=db, blob_store=blob_store)

    engine = SyncEngine(
        client=client,
        db=db,
        blob_store=blob_store,
        auth=auth,
        settings=settings,
        on_doc_indexed=text_indexer.index_document,
    )

    # 1. Initial Sync
    res1 = await engine.sync_once()
    assert res1["status"] == "idle"
    assert res1["changed"] is True
    assert res1["total_docs"] == 1
    assert res1["updated_docs"] == 1

    # Verify DB state
    doc = db.get_document("test-doc-uuid")
    assert doc is not None
    assert doc["visible_name"] == "Quarterly Plan"
    assert doc["pinned"] is True
    assert len(doc["pages"]) == 1
    assert len(doc["files"]) == 3

    # Verify Search Indexing
    search_res = db.search("alphabet")
    if SAMPLE_RM.exists():
        assert len(search_res) >= 1
        assert search_res[0]["doc_id"] == "test-doc-uuid"

    # 2. Subsequent sync without changes should be immediate
    res2 = await engine.sync_once()
    assert res2["status"] == "idle"
    assert res2["changed"] is False

    await http_client.aclose()


@pytest.mark.asyncio
async def test_tasks_notebook_updates_in_place_and_changed_pages_reported(tmp_path, mock_cloud):
    """The Tasks notebook must exist once in the cloud, however often it is rebuilt,
    and a sync must report which pages got new handwriting."""
    from rmcompanion.editor.notebook_editor import NotebookEditor

    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="mock_dev_token", user_token="mock_user_token")
    http_client = httpx.AsyncClient(transport=mock_cloud)
    client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)

    reported: list[dict[str, list[int]]] = []

    async def on_pages_changed(changes: dict[str, list[int]]) -> None:
        reported.append(changes)

    engine = SyncEngine(
        client=client, db=db, blob_store=blob_store, auth=auth, settings=settings,
        on_pages_changed=on_pages_changed,
    )
    await engine.sync_once()
    assert reported == [], "first sync of a library must not trigger a full OCR pass"

    # Push the Tasks notebook twice: one cloud document, updated in place.
    editor = NotebookEditor(db=db, blob_store=blob_store)
    first = editor.append_task_to_tasks_notebook("Book the venue")
    assert await engine.push_local_notebook(first["id"])
    second = editor.append_task_to_tasks_notebook("Send the agenda")
    assert second["id"] == first["id"]
    assert await engine.push_local_notebook(second["id"])

    entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    assert [e.doc_id for e in entries].count(first["id"]) == 1
    assert len(entries) == 2  # the original document plus Tasks

    doc_id = first["id"]
    doc_entry = next(e for e in entries if e.doc_id == doc_id)
    files, _, _ = await client.get_doc_index(doc_entry.hash, doc_id)
    content = json.loads(mock_cloud.blobs[next(e.hash for e in files if e.doc_id.endswith(".content"))])
    before = [p for p in content["cPages"]["pages"] if p.get("deleted", {}).get("value")]
    assert len(before) == 1
    active, = content["pages"]
    assert {e.doc_id for e in files if e.doc_id.endswith(".rm")} == {f"{doc_id}/{active}.rm"}

    # Emulate an offline tablet publishing a page removal before our next upload.
    for page in content["cPages"]["pages"]:
        if page["id"] == active:
            page["deleted"] = {"timestamp": "1:100", "value": 1}
    changed_content = json.dumps(content).encode()
    changed_hash = mock_cloud.put_blob(changed_content)
    for i, file in enumerate(files):
        if file.doc_id.endswith(".content"):
            files[i] = Entry(changed_hash, "0", file.doc_id, 0, len(changed_content))
    changed_doc = format_index(files, schema="4", doc_id=doc_id).encode()
    tablet_doc_hash = mock_cloud.put_blob(changed_doc)
    tablet_entries = [Entry(tablet_doc_hash, e.type, doc_id, len(files), e.size) if e.doc_id == doc_id else e
                      for e in entries]
    tablet_root = mock_cloud.put_blob(format_index(tablet_entries, schema="4").encode())
    mock_cloud.root_hash = tablet_root
    assert not await engine.push_local_notebook(doc_id)
    assert mock_cloud.root_hash == tablet_root
    await engine.sync_once()
    assert db.get_document(doc_id)["pages"] == []
    editor.sync_tasks_to_notebook()
    assert active not in [p["page_id"] for p in db.get_document(doc_id)["pages"]]
    assert await engine.push_local_notebook(doc_id)

    # Folders are written in the same v4 index format the tablet uses.
    assert await engine.create_remote_folder("folder-uuid", "Inbox")
    entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    folder_entry = next(e for e in entries if e.doc_id == "folder-uuid")
    folder_index = mock_cloud.blobs[folder_entry.hash]
    assert folder_index.startswith(b"4\n0:folder-uuid:1:")
    assert hashlib.sha256(folder_index).hexdigest() == folder_entry.hash

    # Change the handwriting on the user's notebook page in the cloud.
    doc_id = "test-doc-uuid"
    root_entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    doc_entry = next(e for e in root_entries if e.doc_id == doc_id)
    file_entries, _, _ = await client.get_doc_index(doc_entry.hash, doc_id)
    new_rm = b"reMarkable .lines file, version=6" + b"\x00" * 40
    new_rm_hash = mock_cloud.put_blob(new_rm)
    file_entries = [
        Entry(hash=new_rm_hash, type="0", doc_id=e.doc_id, subfiles=0, size=len(new_rm)) if e.doc_id.endswith(".rm") else e
        for e in file_entries
    ]
    doc_index = format_index(file_entries, schema="3")
    new_doc_hash = compute_doc_index_hash(file_entries)
    mock_cloud.blobs[new_doc_hash] = doc_index.encode("utf-8")
    root_entries = [
        Entry(hash=new_doc_hash, type=e.type, doc_id=e.doc_id, subfiles=e.subfiles, size=e.size) if e.doc_id == doc_id else e
        for e in root_entries
    ]
    root_text = format_index(root_entries, schema="4")
    mock_cloud.root_hash = mock_cloud.put_blob(root_text.encode("utf-8"))

    await engine.sync_once()
    for task in list(engine._bg_tasks):
        await task
    changed = {k: v for r in reported for k, v in r.items()}
    assert changed.get(doc_id) == [0]

    await http_client.aclose()


@pytest.mark.asyncio
async def test_move_remote_documents_single_root_commit(tmp_path, mock_cloud):
    """Bulk remote moves must update all documents in a single cloud root generation bump."""
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")

    http_client = httpx.AsyncClient(transport=mock_cloud)
    client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    engine = SyncEngine(client=client, db=db, blob_store=blob_store, auth=auth, settings=settings)

    from rmcompanion.editor.notebook_editor import NotebookEditor

    editor = NotebookEditor(db=db, blob_store=blob_store)
    assert await engine.create_remote_folder("folder-dest", "Archive")

    nb1 = editor.create_notebook(title="Meeting 1", initial_text="One")
    nb2 = editor.create_notebook(title="Meeting 2", initial_text="Two")
    assert await engine.push_local_notebook(nb1["id"])
    assert await engine.push_local_notebook(nb2["id"])

    gen_before = mock_cloud.generation
    res = await engine.move_remote_documents([
        ("test-doc-uuid", "folder-dest"),
        (nb1["id"], "folder-dest"),
        (nb2["id"], "folder-dest"),
    ])
    assert set(res["moved"]) == {"test-doc-uuid", nb1["id"], nb2["id"]}
    assert mock_cloud.generation == gen_before + 1
    # Must not stamp last_root_hash so concurrent tablet edits in that root aren't skipped
    assert db.get_state("last_root_hash", "") != mock_cloud.root_hash

    # Confirm every moved document's cloud .metadata now points to folder-dest
    entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    for did in ("test-doc-uuid", nb1["id"], nb2["id"]):
        entry = next(e for e in entries if e.doc_id == did)
        files, _, _ = await client.get_doc_index(entry.hash, did)
        meta_entry = next(f for f in files if f.doc_id.endswith(".metadata"))
        meta = json.loads(mock_cloud.blobs[meta_entry.hash].decode("utf-8"))
        assert meta["parent"] == "folder-dest"

    await http_client.aclose()


@pytest.mark.asyncio
async def test_commit_root_retries_once_on_412_conflict(tmp_path, mock_cloud):
    """A single 412 generation conflict re-reads root and retries once; a second 412 stops."""
    settings = Settings(data_dir=tmp_path)
    db = Database(settings=settings)
    blob_store = BlobStore(settings=settings)
    auth = AuthManager(settings=settings)
    auth.tokens = AuthTokens(device_token="dev", user_token="user")

    http_client = httpx.AsyncClient(transport=mock_cloud)
    client = RMCloudClient(auth=auth, settings=settings, http_client=http_client)
    engine = SyncEngine(client=client, db=db, blob_store=blob_store, auth=auth, settings=settings)

    # Simulate a concurrent tablet root update landing right before our first PUT /sync/v3/root.
    concurrent_entry = Entry(hash="concurrent-doc-hash", type="80000000", doc_id="tablet-doc", subfiles=1, size=10)
    orig_handle = mock_cloud.handle_async_request
    remaining_412s = 1
    root_put_attempts = 0

    async def conflict_once(request: httpx.Request) -> httpx.Response:
        nonlocal remaining_412s, root_put_attempts
        if request.method == "PUT" and "/sync/v3/root" in str(request.url):
            root_put_attempts += 1
            if remaining_412s > 0:
                remaining_412s -= 1
                entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
                new_root = format_index([*entries, concurrent_entry], schema="4").encode("utf-8")
                mock_cloud.root_hash = mock_cloud.put_blob(new_root)
                mock_cloud.generation += 1
                return httpx.Response(412, text="generation mismatch")
        return await orig_handle(request)

    mock_cloud.handle_async_request = conflict_once
    assert await engine.create_remote_folder("folder-retry", "Retry Folder") is True
    assert root_put_attempts == 2

    # Both the concurrent tablet entry and the newly created folder exist in the committed root.
    entries, _, _ = await client.get_root_index(mock_cloud.root_hash)
    doc_ids = {e.doc_id for e in entries}
    assert {"test-doc-uuid", "tablet-doc", "folder-retry"}.issubset(doc_ids)

    # Two consecutive 412s must stop after 1 retry (2 attempts total) and return False.
    remaining_412s = 5
    root_put_attempts = 0
    assert await engine.create_remote_folder("folder-fail", "Fail Folder") is False
    assert root_put_attempts == 2

    await http_client.aclose()
