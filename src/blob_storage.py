"""
Phase 18: 영속 저장소 및 분산 Blob Lease 락 어댑터 (src/blob_storage.py)
- 외부 SDK 없이 Python 표준 라이브러리(urllib, hmac, hashlib)로 Azure Blob Storage REST API 지원
- 컨테이너 임시 디스크 의존 제거: raw-cache, site-backup, manifests, $web, locks 모두 영속 저장소에 저장
- Blob Lease 기반 분산 락(acquire / release) 및 로컬 테스트용 파일 기반 분산 락 에뮬레이터 제공
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import formatdate
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class DistributedLockError(RuntimeError):
    """분산 락(Blob Lease 등) 획득 실패 시 발생하는 예외"""


def parse_azure_connection_string(conn_str: str) -> Dict[str, str]:
    parts: Dict[str, str] = {}
    for seg in conn_str.split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip()] = v.strip()
    return parts


class AzureBlobRestClient:
    """Azure Blob Storage REST API 경량 클라이언트 (Managed Identity Bearer & SharedKey 지원)"""

    API_VERSION = "2021-12-02"

    def __init__(
        self,
        account_name: str,
        account_key: str = "",
        endpoint_suffix: str = "core.windows.net",
        bearer_token: str = "",
    ):
        self.account_name = account_name
        self.account_key = account_key
        self.bearer_token = bearer_token
        self.base_url = f"https://{account_name}.blob.{endpoint_suffix}"

    @classmethod
    def from_connection_string(cls, conn_str: str) -> "AzureBlobRestClient":
        parts = parse_azure_connection_string(conn_str)
        return cls(
            account_name=parts["AccountName"],
            account_key=parts["AccountKey"],
            endpoint_suffix=parts.get("EndpointSuffix", "core.windows.net"),
        )

    @classmethod
    def from_managed_identity(cls, account_name: str, endpoint_suffix: str = "core.windows.net") -> "AzureBlobRestClient":
        """Azure Container Apps(IDENTITY_ENDPOINT) 또는 IMDS Managed Identity에서 Storage OAuth 토큰을 발급받는다."""
        identity_ep = os.environ.get("IDENTITY_ENDPOINT", "").strip()
        identity_hdr = os.environ.get("IDENTITY_HEADER", "").strip()
        if identity_ep and identity_hdr:
            url = f"{identity_ep}?api-version=2019-08-01&resource=https://storage.azure.com/"
            req = urllib.request.Request(url, headers={"X-IDENTITY-HEADER": identity_hdr})
        else:
            url = "http://169.254.169.254/metadata/identity/oauth2/token?api-version=2018-02-01&resource=https://storage.azure.com/"
            req = urllib.request.Request(url, headers={"Metadata": "true"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            token_data = json.loads(resp.read().decode("utf-8"))
        return cls(
            account_name=account_name,
            endpoint_suffix=endpoint_suffix,
            bearer_token=token_data["access_token"],
        )

    def _sign_headers(
        self,
        method: str,
        path: str,
        query_params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        content_length: Optional[int] = None,
    ) -> Dict[str, str]:
        hdrs = dict(headers or {})
        hdrs.setdefault("x-ms-date", formatdate(usegmt=True))
        hdrs.setdefault("x-ms-version", self.API_VERSION)
        if self.bearer_token:
            hdrs["Authorization"] = f"Bearer {self.bearer_token}"
            return hdrs

        # CanonicalizedHeaders
        ms_headers = sorted((k.lower(), v.strip()) for k, v in hdrs.items() if k.lower().startswith("x-ms-"))
        canon_headers = "".join(f"{k}:{v}\n" for k, v in ms_headers)

        # CanonicalizedResource
        canon_resource = f"/{self.account_name}{path}"
        if query_params:
            for k in sorted(query_params.keys(), key=str.lower):
                canon_resource += f"\n{k.lower()}:{query_params[k]}"

        cl_str = str(content_length) if (content_length is not None and content_length > 0) else ""
        ct_str = hdrs.get("Content-Type", "")
        string_to_sign = (
            f"{method}\n"
            f"\n"  # Content-Encoding
            f"\n"  # Content-Language
            f"{cl_str}\n"  # Content-Length
            f"\n"  # Content-MD5
            f"{ct_str}\n"  # Content-Type
            f"\n"  # Date
            f"\n"  # If-Modified-Since
            f"\n"  # If-Match
            f"\n"  # If-None-Match
            f"\n"  # If-Unmodified-Since
            f"\n"  # Range
            f"{canon_headers}{canon_resource}"
        )
        key_bytes = base64.b64decode(self.account_key)
        sig = base64.b64encode(hmac.new(key_bytes, string_to_sign.encode("utf-8"), hashlib.sha256).digest()).decode("utf-8")
        hdrs["Authorization"] = f"SharedKey {self.account_name}:{sig}"
        return hdrs

    def _request(
        self,
        method: str,
        container: str,
        blob_path: str = "",
        query_params: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: bytes = b"",
    ) -> Tuple[int, Dict[str, str], bytes]:
        path = f"/{container}" + (f"/{blob_path.lstrip('/')}" if blob_path else "")
        q_str = ""
        if query_params:
            q_str = "?" + "&".join(f"{k}={v}" for k, v in query_params.items())
        signed = self._sign_headers(method, path, query_params, headers, content_length=len(data))
        req = urllib.request.Request(
            f"{self.base_url}{path}{q_str}",
            data=data if len(data) > 0 else None,
            headers=signed,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read()

    def ensure_container(self, container: str) -> None:
        if container == "$web":
            return
        status, _, body = self._request("PUT", container, query_params={"restype": "container"})
        if status not in (201, 202, 409):
            raise RuntimeError(f"Failed to create container {container}: {status} {body.decode('utf-8', 'ignore')}")

    def put_blob(self, container: str, blob_path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.ensure_container(container)
        headers = {"x-ms-blob-type": "BlockBlob", "Content-Type": content_type}
        status, _, body = self._request("PUT", container, blob_path, headers=headers, data=data)
        if status not in (201, 200):
            raise RuntimeError(f"put_blob failed ({container}/{blob_path}): {status} {body.decode('utf-8', 'ignore')}")

    def get_blob(self, container: str, blob_path: str) -> Optional[bytes]:
        status, _, body = self._request("GET", container, blob_path)
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"get_blob failed ({container}/{blob_path}): {status}")
        return body

    def delete_blob(self, container: str, blob_path: str) -> bool:
        status, _, body = self._request("DELETE", container, blob_path)
        if status == 404:
            return False
        if status not in (200, 202):
            raise RuntimeError(f"delete_blob failed ({container}/{blob_path}): {status} {body.decode('utf-8', 'ignore')}")
        return True

    def list_blobs(self, container: str, prefix: str = "") -> List[str]:
        qp = {"restype": "container", "comp": "list"}
        if prefix:
            qp["prefix"] = prefix
        status, _, body = self._request("GET", container, query_params=qp)
        if status == 404:
            return []
        if status != 200:
            raise RuntimeError(f"list_blobs failed ({container}): {status}")
        root = ET.fromstring(body)
        return [el.text for el in root.findall(".//Blob/Name") if el.text]

    def acquire_lease(self, container: str, blob_path: str, duration: int = 60) -> str:
        # Ensure lock blob exists
        if self.get_blob(container, blob_path) is None:
            self.put_blob(container, blob_path, b"lock", content_type="text/plain")
        headers = {"x-ms-lease-action": "acquire", "x-ms-lease-duration": str(duration)}
        status, resp_hdrs, body = self._request("PUT", container, blob_path, query_params={"comp": "lease"}, headers=headers)
        if status == 409:
            raise DistributedLockError(f"Blob lease already held: {container}/{blob_path}")
        if status != 201:
            raise RuntimeError(f"acquire_lease failed: {status} {body.decode('utf-8', 'ignore')}")
        # Case-insensitive lookup for x-ms-lease-id
        for k, v in resp_hdrs.items():
            if k.lower() == "x-ms-lease-id":
                return v
        raise RuntimeError("Missing x-ms-lease-id header in lease response")

    def renew_lease(self, container: str, blob_path: str, lease_id: str) -> bool:
        headers = {"x-ms-lease-action": "renew", "x-ms-lease-id": lease_id}
        status, _, _ = self._request("PUT", container, blob_path, query_params={"comp": "lease"}, headers=headers)
        return status == 200

    def break_lease(self, container: str, blob_path: str, break_period: int = 0) -> bool:
        headers = {"x-ms-lease-action": "break", "x-ms-lease-break-period": str(break_period)}
        status, _, _ = self._request("PUT", container, blob_path, query_params={"comp": "lease"}, headers=headers)
        return status in (200, 202)

    def release_lease(self, container: str, blob_path: str, lease_id: str) -> None:
        headers = {"x-ms-lease-action": "release", "x-ms-lease-id": lease_id}
        self._request("PUT", container, blob_path, query_params={"comp": "lease"}, headers=headers)

    @contextmanager
    def lease_lock(
        self,
        container: str = "ops-state",
        blob_path: str = "locks/pipeline.lock",
        duration: int = 60,
        renew_interval: int = 20,
    ):
        """고정 기간(15~60초) 임대 + 백그라운드 주기적 갱신. 비정상 종료 시 duration 만료 후 자동 해제."""
        lease_id = self.acquire_lease(container, blob_path, duration=duration)
        stop_evt = threading.Event()

        def _renew_loop():
            while not stop_evt.wait(timeout=max(1, renew_interval)):
                try:
                    self.renew_lease(container, blob_path, lease_id)
                except Exception:
                    break

        renew_thread = threading.Thread(target=_renew_loop, daemon=True)
        renew_thread.start()
        try:
            yield lease_id
        finally:
            stop_evt.set()
            renew_thread.join(timeout=2)
            self.release_lease(container, blob_path, lease_id)


def upload_directory_to_blob(client: AzureBlobRestClient, local_dir: Path, container: str, prefix: str = "") -> List[str]:
    uploaded: List[str] = []
    ct_map = {
        ".html": "text/html; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    for p in sorted(local_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(local_dir).as_posix()
            blob_name = f"{prefix.strip('/')}/{rel}" if prefix else rel
            ct = ct_map.get(p.suffix.lower(), "application/octet-stream")
            client.put_blob(container, blob_name, p.read_bytes(), content_type=ct)
            uploaded.append(blob_name)
    return uploaded


def sync_directory_to_blob(
    client: Any,
    local_dir: Path,
    container: str,
    *,
    validation_passed: bool = False,
    dry_run: bool = False,
    min_file_ratio: float = 0.5,
    min_file_count: int = 5,
    backup_container: str = "ops-state",
    backup_prefix: str = "site-backup",
    notify_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    """$web 전용 안전 삭제 동기화: 백업 -> 신규 업로드 -> 검증/임계값 통과 시에만 오래된 파일 삭제."""
    if container != "$web":
        raise ValueError("sync_directory_to_blob is restricted to '$web' container only")

    existing_blobs = client.list_blobs(container)
    backed_up: List[str] = []
    if existing_blobs:
        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for b in existing_blobs:
            data = client.get_blob(container, b)
            if data is not None:
                client.put_blob(backup_container, f"{backup_prefix.strip('/')}/{ts_tag}/{b}", data)
                backed_up.append(b)

    uploaded = upload_directory_to_blob(client, local_dir, container)
    uploaded_set = set(uploaded)
    stale_blobs = sorted(b for b in existing_blobs if b not in uploaded_set)

    deleted: List[str] = []
    skipped_reason: Optional[str] = None
    if dry_run:
        skipped_reason = "dry_run"
    elif not validation_passed:
        skipped_reason = "validation_failed"
    elif len(uploaded) < min_file_count or (existing_blobs and len(uploaded) < len(existing_blobs) * min_file_ratio):
        skipped_reason = "below_threshold"
        if notify_fn is not None:
            notify_fn(
                "WARNING",
                f"$web deletion sync skipped: uploaded={len(uploaded)}, existing={len(existing_blobs)}, min_count={min_file_count}, min_ratio={min_file_ratio}",
            )
    else:
        for b in stale_blobs:
            if client.delete_blob(container, b):
                deleted.append(b)

    return {
        "uploaded": uploaded,
        "dry_run": dry_run,
        "dry_run_delete": stale_blobs,
        "deleted": deleted,
        "skipped_reason": skipped_reason,
        "backed_up": backed_up,
    }


def download_prefix_from_blob(client: AzureBlobRestClient, container: str, prefix: str, target_dir: Path) -> List[str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded: List[str] = []
    clean_prefix = prefix.strip("/")
    for blob_name in client.list_blobs(container, prefix=clean_prefix):
        data = client.get_blob(container, blob_name)
        if data is None:
            continue
        rel = blob_name[len(clean_prefix):].lstrip("/") if clean_prefix else blob_name
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        downloaded.append(rel)
    return downloaded
