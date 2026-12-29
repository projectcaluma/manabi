import random
import threading
import time
import xml.etree.ElementTree as ET
from enum import Enum
from multiprocessing.pool import ThreadPool
from typing import Any, Dict
from unittest import mock as unittest_mock
from urllib import request
from urllib.error import HTTPError

import pytest
import requests
from wsgidav.util import get_module_logger

from manabi import lock as mlock

from . import mock
from .mock import run_server

_logger = get_module_logger(__name__)

lock_req = b"""
<?xml version="1.0" encoding="utf-8" ?>
<d:lockinfo xmlns:d="DAV:">
  <d:lockscope><d:exclusive/></d:lockscope>
        <d:locktype><d:write/></d:locktype>
          <d:owner>
          <d:href>http://www.contoso.com/~user/contact.htm</d:href>
        </d:owner>
</d:lockinfo>
""".strip()


def http(method, url, token=None, data=None):
    try:
        opener = request.build_opener(request.HTTPHandler)
        req = request.Request(url)
        if data:
            req.data = data
        if method == "LOCK":
            req.add_header("Content-type", "application/xml")
            # Lock refresh path
            if not token:
                req.data = lock_req
        if token:
            req.add_header("Lock-Token", token)
            ifstr = f"<{url}> (<{token}>)"
            req.add_header("If", ifstr)
        req.get_method = lambda: method  # type: ignore
        res = opener.open(req)
        try:
            return res, res.read()
        finally:
            _logger.debug(f"xhttp-test-method {method}: {res.status}")
            res.close()
    except HTTPError as e:
        _logger.debug(f"xhttp-test-mathod {method}: {e.status}")
        raise e


def get_lock_token(xml):
    root = ET.fromstring(xml)
    res = root[0][0][5][0].text
    _logger.debug(f"xtoken {res}")
    return res


def test_connection(server_dir, postgres_dsn):
    config = mock.get_config(server_dir, postgres_dsn)
    lock_storage = config["lock_storage"]
    assert isinstance(lock_storage, mlock.ManabiDbLockStorage)
    lock_storage.cleanup()


def test_lock(config: Dict[str, Any], server):
    expect = str(time.time()).encode("UTF-8")
    req = mock.make_req(config)
    assert requests.get(req).status_code == 200
    try:
        res, xml = http("LOCK", req)
        token = get_lock_token(xml)
        assert res.status == 200
        res, xml = http("LOCK", req, token=token)
        assert res.status == 200
        res, _ = http("PUT", req, token=token, data=expect)
        assert res.status == 204
        res, data = http("GET", req, token=token)
        assert res.status == 200
        assert data == expect
    finally:
        res, xml = http("UNLOCK", req, token=token)


def test_lock_two_server(server_dir, lock_storage):
    storage = lock_storage
    config = mock.get_config(server_dir, storage)
    config2 = mock.get_config(server_dir, storage)
    config2["port"] = 8082
    with run_server(config), run_server(config2):
        expect = str(time.time()).encode("UTF-8")
        req = req2 = mock.make_req(config)
        req2 = req.replace("http://localhost:8081/dav/", "http://localhost:8082/dav/")
        assert requests.get(req).status_code == 200
        assert requests.get(req2).status_code == 200
        assert requests.get(req).status_code == 200
        try:
            res, xml = http("LOCK", req)
            token = get_lock_token(xml)
            assert res.status == 200

            with pytest.raises(HTTPError) as e:
                # Now the other server should fail without token
                res, xml = http("LOCK", req2)

            assert e.value.status == 423

            # Switch server
            res, xml = http("LOCK", req2, token=token)
            assert res.status == 200
            res, _ = http("PUT", req2, token=token, data=expect)
            assert res.status == 204
            res, data = http("GET", req2, token=token)
            assert res.status == 200
            assert data == expect
        finally:
            res, xml = http("UNLOCK", req, token=token)


class Results(Enum):
    LOCKED_AND_UNLOCKED = 1
    LOCKED_UNLOCK_FAILED = 2
    FIRST_LOCK_FAILED = 3
    UNKNOWN_ERROR = 4
    SERVER_ERROR = 5
    SUCCESS = 6


def run_concurrent_test(server_dir, lock_storage, test, eval_func, nopool=False):
    storage = lock_storage
    config = mock.get_config(server_dir, storage)
    config2 = mock.get_config(server_dir, storage)
    config2["port"] = 8082
    with run_server(config), run_server(config2):
        req = req2 = mock.make_req(config)
        req2 = req.replace("http://localhost:8081/dav/", "http://localhost:8082/dav/")
        reqs = [req] * 50 + [req2] * 50
        random.shuffle(reqs)
        overall_success = None
        if nopool:
            for res, msg in map(test, reqs):
                overall_success = eval_func(overall_success, res, msg)
        else:
            with ThreadPool(8) as pool:
                for res, msg in pool.imap(test, reqs):
                    overall_success = eval_func(overall_success, res, msg)
        assert overall_success


def run_req_test(req):
    try:
        code = requests.get(req).status_code
        return (Results.SUCCESS, code)
    except HTTPError as e:
        if e.status == 500:
            return (Results.SERVER_ERROR, e)
        return (Results.UNKNOWN_ERROR, e)


def evaluate_req(overall_success, res, msg):
    assert res == Results.SUCCESS, msg
    return True


def test_req_spam_server(server_dir, lock_storage):
    run_concurrent_test(server_dir, lock_storage, run_req_test, evaluate_req)


def run_lock_test(req):
    locked = False
    try:
        requests.get(req)
        res, xml = http("LOCK", req)
        # Test condition: If we can lock the file, we should also be able to unlock the file
        if res.status in (200, 204):
            locked = True
            time.sleep(random.random() / 4)
            token = get_lock_token(xml)
            res, xml = http("UNLOCK", req, token=token)
            if res.status in (200, 204):
                return (Results.LOCKED_AND_UNLOCKED, f"status: {res.status}")
            return (Results.LOCKED_UNLOCK_FAILED, f"status: {res.status}")
        return (Results.FIRST_LOCK_FAILED, f"status: {res.status}")
    except HTTPError as e:
        if e.status == 500:
            return (Results.SERVER_ERROR, e)
        if locked:
            return (Results.LOCKED_UNLOCK_FAILED, e)
        else:
            if e.status == 423:
                return (Results.FIRST_LOCK_FAILED, e)
            return (Results.UNKNOWN_ERROR, e)
    except Exception as e:
        return (False, e)


# Currently not used, since double locks of the same file are possible, but this is good
# enough for our purposes
def evaluate_result_strict(overall_success, res, msg):
    if overall_success is None:
        overall_success = False
    msg = str(msg)
    if res == Results.LOCKED_AND_UNLOCKED:
        overall_success = True
    elif res == Results.LOCKED_UNLOCK_FAILED:
        raise AssertionError(f"File locked, but unlock failed: {msg}")
    elif res == Results.FIRST_LOCK_FAILED:
        pass
    elif res == Results.UNKNOWN_ERROR:
        raise AssertionError(f"Locking failed with a unknown error: {msg}")
    return overall_success


# Only SERVER_ERROR (500) is a failure, this happens when dict becomes inconsistent
def evaluate_result_loose(overall_success, res, msg):
    if overall_success is None:
        overall_success = False
    msg = str(msg)
    if res == Results.LOCKED_AND_UNLOCKED:
        overall_success = True
    elif res == Results.SERVER_ERROR:
        raise AssertionError(f"wsgidav has thrown a server error (500): {msg}")
    elif res == Results.UNKNOWN_ERROR:
        raise AssertionError(f"Locking failed with a unknown error: {msg}")
    return overall_success


def test_lock_spam_server(server_dir, lock_storage):
    run_concurrent_test(server_dir, lock_storage, run_lock_test, evaluate_result_strict)


def test_lock_chaos_spam_server(chaos, server_dir, postgres_dsn):
    run_concurrent_test(server_dir, postgres_dsn, run_lock_test, evaluate_result_strict)


_thread_count = 0
_local = threading.local()


def run_postgres_lock_test(dsn):
    global _thread_count
    if not hasattr(_local, "lock"):
        storage = mlock.ManabiDbLockStorage(600, dsn)
        storage.open()
        # We don't care about cyclic dependencies in pytest, let gc handle it
        storage._lock._keep_alive = storage  # type: ignore
        _local.lock = storage._lock
    lock = _local.lock
    try:
        lock.acquire()
        _thread_count += 1
        assert _thread_count == 1
        time.sleep(random.random() / 8)
        assert _thread_count == 1
        time.sleep(random.random() / 8)
        assert _thread_count == 1
    except Exception as e:
        return e
    finally:
        _thread_count -= 1
        lock.release()
    return None


def test_postgres_lock(chaos, postgres_dsn):
    global _thread_count

    _thread_count = 0
    reqs = [postgres_dsn] * 50
    with ThreadPool(8) as pool:
        for res in pool.imap(run_postgres_lock_test, reqs):
            if res:
                raise res


def _make_lock_dict(
    scope: str = "exclusive",
    depth: str = "infinity",
    timeout: float = 300,
) -> dict[str, Any]:
    return {
        "root": "/",
        "type": "write",
        "scope": scope,
        "depth": depth,
        "owner": b"<owner>tester</owner>",
        "timeout": timeout,
        "principal": "tester",
    }


def _set_expire(storage: mlock.ManabiDbLockStorage, token: str, expire: float) -> None:
    with storage._lock:
        lock = storage._dict[token]
        lock["expire"] = expire
        storage._dict[token] = lock


def test_get_lock_list_avoids_n_plus_one(postgres_dsn):
    storage = mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=0.0)
    storage._dict.cleanup()
    try:
        for i in range(50):
            storage.create(f"/other/{i}/doc.docx", _make_lock_dict())

        root_lock = storage.create("/dir", _make_lock_dict())
        child_lock = storage.create("/dir/sub/file.docx", _make_lock_dict())

        with unittest_mock.patch.object(
            storage, "execute", wraps=storage.execute
        ) as mock_execute:
            children = storage.get_lock_list(
                "/dir/sub/file.docx",
                include_root=False,
                include_children=True,
                token_only=False,
            )
            assert children == []
            # LOCK TABLE + 1 prefix SELECT (no full-table N+1 scan)
            assert mock_execute.call_count == 2

        with unittest_mock.patch.object(
            storage, "execute", wraps=storage.execute
        ) as mock_execute:
            locks = storage.get_lock_list(
                "/dir",
                include_root=True,
                include_children=True,
                token_only=False,
            )
            assert {lock["token"] for lock in locks} == {
                root_lock["token"],
                child_lock["token"],
            }
            # LOCK TABLE + 1 URL2TOKEN SELECT + 1 batch ANY(%s) SELECT
            assert mock_execute.call_count == 3
    finally:
        storage._dict.cleanup()


def test_get_lock_list_hierarchy_and_special_chars(postgres_dsn):
    storage = mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=0.0)
    storage._dict.cleanup()
    try:
        root_lock = storage.create("/", _make_lock_dict())
        ab_lock = storage.create("/a/b", _make_lock_dict())
        ab_child = storage.create("/a/b/file.docx", _make_lock_dict())
        abc_sibling = storage.create("/a/bc/file.docx", _make_lock_dict())
        special_child = storage.create(
            r"/dir_1/100%/sub\x/file.docx", _make_lock_dict()
        )
        wildcard_decoy = storage.create(
            r"/dirX1/100abc/sub\x/file.docx", _make_lock_dict()
        )
        expired_child = storage.create("/a/b/expired.docx", _make_lock_dict())
        _set_expire(storage, expired_child["token"], time.time() - 60)

        # Dangling URL2TOKEN pointing to a non-existent token
        storage._dict["URL2TOKEN:/a/b/dangling.docx"] = ["opaquelocktoken:missing"]

        # Shared lock with one active token and one dangling token
        shared_live = storage.create(
            "/shared_dangling.docx", _make_lock_dict(scope="shared")
        )
        storage._dict["URL2TOKEN:/shared_dangling.docx"] = [
            shared_live["token"],
            "opaquelocktoken:missing-shared",
        ]

        # Root "/" root-only vs children-only vs both
        assert storage.get_lock_list(
            "/", include_root=True, include_children=False, token_only=True
        ) == [root_lock["token"]]

        root_children = set(
            storage.get_lock_list(
                "/", include_root=False, include_children=True, token_only=True
            )
        )
        assert root_children == {
            ab_lock["token"],
            ab_child["token"],
            abc_sibling["token"],
            special_child["token"],
            wildcard_decoy["token"],
            shared_live["token"],
        }
        # Expired and dangling children were purged during traversal
        assert expired_child["token"] not in storage._dict
        assert "URL2TOKEN:/a/b/expired.docx" not in storage._dict
        assert "URL2TOKEN:/a/b/dangling.docx" not in storage._dict
        assert storage._dict["URL2TOKEN:/shared_dangling.docx"] == [
            shared_live["token"]
        ]

        root_and_children = set(
            storage.get_lock_list(
                "/", include_root=True, include_children=True, token_only=True
            )
        )
        assert root_and_children == root_children | {root_lock["token"]}

        # Sibling prefix "/a/bc/file.docx" must not match children of "/a/b"
        ab_children_full = storage.get_lock_list(
            "/a/b", include_root=False, include_children=True, token_only=False
        )
        assert [lock["token"] for lock in ab_children_full] == [ab_child["token"]]
        assert isinstance(ab_children_full[0]["owner"], bytes)

        # SQL LIKE wildcards (_, %, \) must be matched literally
        special_matches = storage.get_lock_list(
            r"/dir_1/100%/sub\x",
            include_root=False,
            include_children=True,
            token_only=True,
        )
        assert special_matches == [special_child["token"]]
    finally:
        storage._dict.cleanup()


def test_cleanup_stale_locks(postgres_dsn):
    storage = mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=0.0)
    storage._dict.cleanup()
    try:
        active = storage.create("/active.docx", _make_lock_dict())
        expired = storage.create("/expired.docx", _make_lock_dict())
        _set_expire(storage, expired["token"], time.time() - 60)

        infinite = storage.create("/infinite.docx", _make_lock_dict())
        _set_expire(storage, infinite["token"], -1)

        shared_active = storage.create("/shared.docx", _make_lock_dict(scope="shared"))
        shared_expired = storage.create("/shared.docx", _make_lock_dict(scope="shared"))
        _set_expire(storage, shared_expired["token"], time.time() - 120)

        # Simulate pre-existing orphaned and empty URL2TOKEN entries
        storage._dict["URL2TOKEN:/orphan.docx"] = ["opaquelocktoken:does-not-exist"]
        storage._dict["URL2TOKEN:/empty.docx"] = []

        deleted = storage.cleanup_stale_locks()
        # 2 expired lock rows + 3 deleted URL2TOKEN rows (expired, orphan, empty)
        assert deleted == 5

        assert active["token"] in storage._dict
        assert "URL2TOKEN:/active.docx" in storage._dict
        assert infinite["token"] in storage._dict
        assert "URL2TOKEN:/infinite.docx" in storage._dict

        assert expired["token"] not in storage._dict
        assert "URL2TOKEN:/expired.docx" not in storage._dict
        assert "URL2TOKEN:/orphan.docx" not in storage._dict
        assert "URL2TOKEN:/empty.docx" not in storage._dict

        assert shared_expired["token"] not in storage._dict
        assert shared_active["token"] in storage._dict
        assert storage._dict["URL2TOKEN:/shared.docx"] == [shared_active["token"]]
        assert storage.get_lock_list(
            "/shared.docx", include_root=True, include_children=False, token_only=True
        ) == [shared_active["token"]]
    finally:
        storage._dict.cleanup()


def test_probabilistic_cleanup_stale_locks(postgres_dsn):
    with pytest.raises(ValueError, match="cleanup_probability"):
        mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=-0.1)
    with pytest.raises(ValueError, match="cleanup_probability"):
        mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=1.1)

    storage = mlock.ManabiDbLockStorage(600, postgres_dsn, cleanup_probability=0.01)
    storage._dict.cleanup()
    try:
        stale1 = storage.create("/stale1.docx", _make_lock_dict())
        _set_expire(storage, stale1["token"], time.time() - 60)

        # Above threshold -> stale lock is NOT cleaned up
        with unittest_mock.patch("manabi.lock.random.random", return_value=0.5):
            live = storage.create("/live.docx", _make_lock_dict())
        assert stale1["token"] in storage._dict
        assert "URL2TOKEN:/stale1.docx" in storage._dict

        # Below threshold on create() -> stale lock IS cleaned up
        with unittest_mock.patch("manabi.lock.random.random", return_value=0.005):
            live2 = storage.create("/live2.docx", _make_lock_dict())
        assert stale1["token"] not in storage._dict
        assert "URL2TOKEN:/stale1.docx" not in storage._dict
        assert live["token"] in storage._dict
        assert live2["token"] in storage._dict

        # Below threshold on refresh() -> stale lock IS cleaned up
        stale2 = storage.create("/stale2.docx", _make_lock_dict())
        _set_expire(storage, stale2["token"], time.time() - 60)
        with unittest_mock.patch("manabi.lock.random.random", return_value=0.001):
            storage.refresh(live["token"], timeout=120)
        assert stale2["token"] not in storage._dict
        assert "URL2TOKEN:/stale2.docx" not in storage._dict

        # Below threshold on delete() -> stale lock IS cleaned up
        stale3 = storage.create("/stale3.docx", _make_lock_dict())
        _set_expire(storage, stale3["token"], time.time() - 60)
        with unittest_mock.patch("manabi.lock.random.random", return_value=0.001):
            storage.delete(live2["token"])
        assert stale3["token"] not in storage._dict
        assert "URL2TOKEN:/stale3.docx" not in storage._dict
    finally:
        storage._dict.cleanup()
