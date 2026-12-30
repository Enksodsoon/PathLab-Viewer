import asyncio
import base64
import hashlib
import inspect
import io
import json
import tarfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import tifffile
from argon2 import PasswordHasher
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from httpx import Response
from PIL import Image
from sqlalchemy import select, text
from wsi_viewer.auth import issue_recovery_code
from wsi_viewer.cli import main as cli_main
from wsi_viewer.config import Settings
from wsi_viewer.database import create_schema, session_factory
from wsi_viewer.domain import SlideState
from wsi_viewer.identity import DEFAULT_ORGANIZATION_ID, ensure_default_owner_membership
from wsi_viewer.main import create_app
from wsi_viewer.models import (
    AnalysisRun,
    DesktopCredential,
    DesktopIngest,
    EvidenceBundle,
    Job,
    OrganizationMembership,
    PathObjectMeasurement,
    PathObjectMetadata,
    Slide,
    User,
)
from wsi_viewer.readiness import ALEMBIC_HEAD
from wsi_viewer.security import hash_password
from wsi_viewer.study_pack_contract import canonical_json

_EVIDENCE_PRIVATE_KEY = Ed25519PrivateKey.generate()
_EVIDENCE_PUBLIC_KEY = _EVIDENCE_PRIVATE_KEY.public_key().public_bytes(
    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
)


def _client(tmp_path: Path, *, ome_dynamic_enabled: bool = True) -> TestClient:
    tmp_path.mkdir(parents=True, exist_ok=True)
    signer_path = tmp_path / "trusted-evidence-signers.json"
    signer_path.write_text(json.dumps({
        "schema": "pathlab.trusted-signers/1",
        "keys": [{
            "keyId": hashlib.sha256(_EVIDENCE_PUBLIC_KEY).hexdigest(),
            "publicKeyDer": base64.urlsafe_b64encode(_EVIDENCE_PUBLIC_KEY).decode().rstrip("="),
            "allowedUse": "evidence",
        }],
    }))
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.sqlite3'}",
        data_root=tmp_path / "data",
        secret_key="test-secret-that-is-long-enough",
        secure_cookies=False,
        tus_internal_upload_dir=tmp_path / "tus",
        annotations_enabled=True,
        desktop_ome_dynamic_enabled=ome_dynamic_enabled,
        evidence_trusted_signers_path=signer_path,
    )
    create_schema(settings)
    with session_factory(settings)() as database:
        database.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        database.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:head)"),
            {"head": ALEMBIC_HEAD},
        )
        admin = User(username="admin", password_hash=hash_password("correct horse battery"))
        database.add(admin)
        database.flush()
        ensure_default_owner_membership(database, admin)
        database.commit()
    return TestClient(create_app(settings))


def _login(client: TestClient, password: str = "correct horse battery") -> str:
    response = client.post(
        "/api/v1/auth/session",
        json={"username": "admin", "password": password},
    )
    assert response.status_code == 201
    return str(response.json()["csrfToken"])


def _has_error(response: Response, status_code: int, code: str) -> bool:
    return response.status_code == status_code and response.json() == {"detail": {"code": code}}


def _signed_evidence(slide_sha: str, revision: str) -> dict[str, object]:
    private = _EVIDENCE_PRIVATE_KEY
    public = _EVIDENCE_PUBLIC_KEY
    value: dict[str, object] = {
        "schema": "pathlab.ai-evidence/1",
        "bundleId": "bundle-delivery-1",
        "source": {"slideSha256": slide_sha, "revision": revision},
        "pack": {
            "id": "od-watershed-v1",
            "version": "1",
            "manifestSha256": "c" * 64,
            "preprocessing": "od-v1",
            "artifacts": [],
            "allowedUse": "private-research",
            "validationStatus": "experimental",
        },
        "status": "completed",
        "researchOnly": True,
        "notDiagnostic": True,
        "reviewRequired": True,
        "coordinates": {
            "space": "source-pixel",
            "originX": 0,
            "originY": 0,
            "scaleX": 1,
            "scaleY": 1,
        },
        "evidence": [],
        "cellAggregates": [],
        "ihcDescriptors": [],
        "citations": [],
        "qc": {
            "focus": 0.9,
            "tissueFraction": 0.7,
            "uncertainty": 0.2,
            "abstentionReasons": [],
        },
        "provenance": {
            "createdAt": "2026-08-22T00:00:00Z",
            "codeRevision": "test",
            "offlineAnalysis": True,
        },
    }
    digest = hashlib.sha256(canonical_json(value).encode()).hexdigest()
    value["manifestSha256"] = digest
    value["signature"] = {
        "algorithm": "Ed25519",
        "keyId": hashlib.sha256(public).hexdigest(),
        "publicKeyDer": base64.urlsafe_b64encode(public).decode().rstrip("="),
        "value": base64.urlsafe_b64encode(private.sign(f"pathlab.ai-evidence/1\n{digest}".encode()))
        .decode()
        .rstrip("="),
    }
    return value


def _desktop_authorization(
    client: TestClient, password: str = "correct horse battery"
) -> dict[str, str]:
    csrf = _login(client, password)
    pairing = client.post(
        "/api/v1/desktop/pairings",
        json={"deviceName": "PathLab Forge ingest test"},
    ).json()
    assert (
        client.post(
            "/api/v1/desktop/pairings/approve",
            headers={"X-CSRF-Token": csrf},
            json={"userCode": pairing["userCode"]},
        ).status_code
        == 204
    )
    exchanged = client.post(
        "/api/v1/desktop/pairings/exchange",
        json={
            "deviceCode": pairing["deviceCode"],
            "deviceSecret": pairing["deviceSecret"],
        },
    )
    assert exchanged.status_code == 200
    return {"Authorization": f"Bearer {exchanged.json()['accessToken']}"}


def _demote_default_owner(client: TestClient) -> None:
    with session_factory(client.app.state.settings)() as database:
        admin_id = database.scalar(select(User.id).where(User.username == "admin"))
        membership = database.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.user_id == admin_id,
                OrganizationMembership.role == "owner",
                OrganizationMembership.status == "active",
            )
        )
        assert membership is not None
        membership.role = "admin"
        database.commit()


def test_capacity_desktop_cleanup_is_run_bound_idempotent_and_revokes_credentials(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        pairing = client.post(
            "/api/v1/desktop/pairings",
            json={"deviceName": "Synthetic capacity 123456"},
        ).json()
        assert (
            client.post(
                "/api/v1/desktop/pairings/approve",
                headers={"X-CSRF-Token": csrf},
                json={"userCode": pairing["userCode"]},
            ).status_code
            == 204
        )
        exchanged = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        ).json()
        authorization = {"Authorization": f"Bearer {exchanged['accessToken']}"}
        created = client.post(
            "/api/v1/desktop/ingests",
            headers=authorization,
            json={
                "displayName": "Synthetic capacity 123456",
                "artifactRevisionId": "capacity-123456",
                "packageLength": 1,
                "packageSha256": "a" * 64,
                "manifestSha256": "b" * 64,
            },
        )
        assert created.status_code == 201
        ingest_id = created.json()["id"]

        for _ in range(2):
            cleanup = client.post(
                "/api/v1/admin/capacity-sentinels/123456/desktop-cleanup",
                headers={
                    "X-CSRF-Token": csrf,
                    "X-PathLab-Synthetic-Run": "123456",
                },
            )
            assert cleanup.status_code == 204

        assert client.get("/api/v1/desktop/credential", headers=authorization).status_code == 401
        with session_factory(client.app.state.settings)() as database:
            assert database.get(DesktopIngest, ingest_id) is None

        replay = client.post(
            "/api/v1/admin/capacity-sentinels/123456/desktop-cleanup",
            headers={
                "X-CSRF-Token": csrf,
                "X-PathLab-Synthetic-Run": "other-run",
            },
        )
        assert _has_error(replay, 400, "SYNTHETIC_RUN_REQUIRED")


def _streaming_prepared_package(path: Path) -> tuple[str, str, int, int]:
    jpeg = io.BytesIO()
    Image.new("RGB", (1, 1), "white").save(jpeg, format="JPEG", quality=85)
    jpeg_bytes = jpeg.getvalue()
    files = {
        "derivative/slide.dzi": (
            b'<Image TileSize="512" Overlap="1" Format="jpg"><Size Width="1" Height="1"/></Image>'
        ),
        "derivative/slide_files/0/0_0.jpg": jpeg_bytes,
        "derivative/thumbnail.jpg": jpeg_bytes,
    }
    inventory = b"".join(
        json.dumps(
            {
                "path": name,
                "size": len(value),
                "sha256": hashlib.sha256(value).hexdigest(),
            },
            separators=(",", ":"),
        ).encode()
        + b"\n"
        for name, value in files.items()
    )
    derivative_bytes = sum(map(len, files.values()))
    manifest = {
        "schema": "pathlab-prepared-slide/v2",
        "producer": {"name": "PathLab Forge", "version": "test"},
        "provenance": {
            "artifactRevisionId": "artifact-streaming",
            "configurationRevision": "a" * 64,
            "sourceFingerprint": "b" * 64,
            "series": 0,
            "crop": {"x": 0, "y": 0, "width": 1, "height": 1},
            "downsample": 1,
            "coordinateTransform": {"translateX": 0, "translateY": 0, "scale": 1},
            "calibration": {"pixelSizeX": 0.25, "pixelSizeY": 0.25, "unit": "µm"},
        },
        "slide": {
            "width": 1,
            "height": 1,
            "tileSize": 512,
            "overlap": 1,
            "format": "jpg",
            "encoding": {
                "codec": "jpeg",
                "quality": 85,
                "selector": "quality-gated-v1",
                "qualityProfile": "pathlab-visual-v1",
            },
        },
        "inventory": {
            "format": "ndjson-v1",
            "path": "inventory.ndjson",
            "sha256": hashlib.sha256(inventory).hexdigest(),
            "fileCount": len(files),
            "derivativeBytes": derivative_bytes,
        },
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    with tarfile.open(path, "w") as archive:
        for name, value in {
            "manifest.json": manifest_bytes,
            "manifest.sha256": manifest_sha.encode(),
            "inventory.ndjson": inventory,
            **files,
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(value))
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        manifest_sha,
        derivative_bytes,
        len(files),
    )


def _dynamic_ome(path: Path) -> str:
    full = np.zeros((1024, 1024, 3), dtype=np.uint8)
    with tifffile.TiffWriter(path, ome=True, bigtiff=True) as writer:
        writer.write(
            full,
            metadata={
                "axes": "YXS",
                "PhysicalSizeX": 0.375,
                "PhysicalSizeXUnit": "µm",
                "PhysicalSizeY": 0.375,
                "PhysicalSizeYUnit": "µm",
            },
            photometric="ycbcr",
            compression="jpeg",
            compressionargs={"level": 75},
            tile=(512, 512),
            subifds=1,
        )
        writer.write(
            full[::2, ::2],
            photometric="ycbcr",
            compression="jpeg",
            compressionargs={"level": 75},
            tile=(512, 512),
            subfiletype=1,
        )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_health_and_readiness(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/livez").json() == {"status": "live"}
        assert client.get("/readyz").status_code == 200


def test_admin_session_requires_valid_password(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.post(
            "/api/v1/auth/session", json={"username": "admin", "password": "incorrect"}
        )
        assert response.status_code == 401


def test_malformed_stored_password_hash_returns_invalid_credentials(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        with session_factory(client.app.state.settings)() as database:
            user = database.scalar(select(User).where(User.username == "admin"))
            assert user is not None
            user.password_hash = "$argon2id$malformed-private-hash"
            database.commit()

        response = client.post(
            "/api/v1/auth/session",
            json={"username": "admin", "password": "private submitted password"},
        )

        assert _has_error(response, 401, "INVALID_CREDENTIALS")


def test_authenticated_session_can_refresh_its_csrf_token(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert _has_error(
            client.get("/api/v1/auth/session"),
            401,
            "AUTH_REQUIRED",
        )
        csrf = _login(client)
        refreshed = client.get("/api/v1/auth/session")
        assert refreshed.status_code == 200
        assert refreshed.json() == {"csrfToken": csrf}
        assert refreshed.headers["cache-control"] == "no-store"


def test_desktop_pairing_is_short_lived_one_time_and_revocable(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        started = client.post(
            "/api/v1/desktop/pairings",
            json={"deviceName": "PathLab Forge test device"},
        )
        assert started.status_code == 201
        pairing = started.json()
        assert pairing["verificationUrl"].endswith(f"/admin/connect?code={pairing['userCode']}")
        assert pairing["verificationUrlComplete"] == pairing["verificationUrl"]
        assert pairing["pollIntervalSeconds"] == 5

        pending = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        )
        assert _has_error(pending, 409, "PAIRING_PENDING")

        csrf = _login(client)
        approved = client.post(
            "/api/v1/desktop/pairings/approve",
            headers={"X-CSRF-Token": csrf},
            json={"userCode": pairing["userCode"]},
        )
        assert approved.status_code == 204

        exchanged = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        )
        assert exchanged.status_code == 200
        credential = exchanged.json()
        assert set(credential["scopes"]) == {
            "desktop:ingest",
            "slides:private:read",
            "annotations:sync",
            "results:sync",
            "library:read",
            "slides:offline:read",
            "library:sync",
        }

        replay = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        )
        assert _has_error(replay, 409, "PAIRING_ALREADY_EXCHANGED")

        authorization = {"Authorization": f"Bearer {credential['accessToken']}"}
        capabilities = client.get("/api/v1/desktop/capabilities", headers=authorization)
        assert capabilities.status_code == 200
        assert capabilities.json()["recommendedChunkBytes"] == 64 * 1024 * 1024
        assert capabilities.json()["inventoryFormats"] == [
            "manifest-files-v1",
            "ndjson-v1",
        ]
        assert capabilities.json()["ingestModes"] == [
            "prepared-v2",
            "ome-dynamic-v1",
        ]
        assert capabilities.json()["omeProfiles"] == [
            {
                "id": "ome-dynamic-v1",
                "pixelType": "uint8",
                "channels": 3,
                "colorSpace": "sRGB",
                "tileWidth": 512,
                "tileHeight": 512,
                "pyramidFactor": 2,
                "compression": "jpeg",
                "jpegQuality": 75,
                "tiffKinds": ["classic", "bigtiff"],
                "nativeJpegTiles": True,
                "persistedSha256": True,
            }
        ]
        status = client.get("/api/v1/desktop/credential", headers=authorization)
        assert status.status_code == 200
        identity = status.json()
        with session_factory(client.app.state.settings)() as database:
            owner_id = database.scalar(select(User.id).where(User.username == "admin"))
            assert owner_id is not None
            verifier = hashlib.sha256(credential["accessToken"].encode()).hexdigest()
            assert database.get(DesktopCredential, verifier) is not None

        public_id = identity["credentialId"]
        assert isinstance(public_id, str) and public_id.strip()
        assert identity == {
            "organizationId": DEFAULT_ORGANIZATION_ID,
            "userId": owner_id,
            "credentialId": public_id,
            "deviceName": "PathLab Forge test device",
            "scopes": credential["scopes"],
            "expiresAt": credential["expiresAt"],
            "revoked": False,
        }
        assert credential["accessToken"] not in status.text
        assert verifier not in status.text
        assert client.get("/api/v1/desktop/credential", headers=authorization).json() == identity

        other_authorization = _desktop_authorization(client)
        other = client.get("/api/v1/desktop/credential", headers=other_authorization)
        assert other.status_code == 200
        assert other.json()["userId"] == owner_id
        assert other.json()["credentialId"] != public_id
        assert (
            client.post("/api/v1/desktop/credential/revoke", headers=authorization).status_code
            == 204
        )
        assert _has_error(
            client.get("/api/v1/desktop/credential", headers=authorization),
            401,
            "DESKTOP_CREDENTIAL_INVALID",
        )


def test_desktop_pairing_exchange_fails_after_owner_is_demoted(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        pairing = client.post(
            "/api/v1/desktop/pairings",
            json={"deviceName": "Approved before owner demotion"},
        ).json()
        csrf = _login(client)
        assert (
            client.post(
                "/api/v1/desktop/pairings/approve",
                headers={"X-CSRF-Token": csrf},
                json={"userCode": pairing["userCode"]},
            ).status_code
            == 204
        )

        _demote_default_owner(client)

        exchanged = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        )
        assert _has_error(exchanged, 403, "LEGACY_ADMIN_FORBIDDEN")
        with session_factory(client.app.state.settings)() as database:
            assert database.scalar(select(DesktopCredential.id)) is None


def test_demoted_owner_credential_is_denied_but_can_revoke_itself(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        authorization = _desktop_authorization(client)
        _demote_default_owner(client)

        denied = client.get("/api/v1/desktop/credential", headers=authorization)
        assert _has_error(denied, 403, "LEGACY_ADMIN_FORBIDDEN")
        assert (
            client.post("/api/v1/desktop/credential/revoke", headers=authorization).status_code
            == 204
        )
        with session_factory(client.app.state.settings)() as database:
            stored = database.scalar(select(DesktopCredential))
            assert stored is not None
            assert stored.revoked_at is not None


def test_desktop_ingest_finalizes_streaming_package_in_background(
    tmp_path: Path,
) -> None:
    package = tmp_path / "slide.plslide"
    package_sha, manifest_sha, derivative_bytes, derivative_files = _streaming_prepared_package(
        package
    )
    with _client(tmp_path) as client:
        authorization = _desktop_authorization(client)
        created = client.post(
            "/api/v1/desktop/ingests",
            headers=authorization,
            json={
                "displayName": "Streaming prepared slide",
                "artifactRevisionId": "artifact-streaming",
                "packageLength": package.stat().st_size,
                "packageSha256": package_sha,
                "manifestSha256": manifest_sha,
                "derivativeBytes": derivative_bytes,
                "derivativeFileCount": derivative_files,
            },
        )
        assert created.status_code == 201
        body = created.json()
        uploaded = client.patch(
            body["uploadUrl"],
            headers={**authorization, "Upload-Offset": "0"},
            content=package.read_bytes(),
        )
        assert uploaded.status_code == 202
        assert uploaded.json()["status"] in {"finalizing", "ready_private"}

        deadline = time.monotonic() + 5
        current = uploaded
        while current.json()["status"] == "finalizing" and time.monotonic() < deadline:
            time.sleep(0.02)
            current = client.get(
                f"/api/v1/desktop/ingests/{body['id']}",
                headers=authorization,
            )
        assert current.json()["status"] == "ready_private"
        assert current.json()["slideId"]
        assert (
            client.get(
                f"/api/v1/desktop/slides/{current.json()['slideId']}",
                headers=authorization,
            ).status_code
            == 200
        )
        client.app.state.desktop_ingest_finalizer.enqueue(body["id"])
        client.app.state.desktop_ingest_finalizer.enqueue(body["id"])
        time.sleep(0.05)
        with session_factory(client.app.state.settings)() as database:
            assert len(list(database.scalars(select(Slide)))) == 1


def test_desktop_ome_ingest_finalizes_without_stored_dzi(tmp_path: Path) -> None:
    ome = tmp_path / "dynamic.ome.tif"
    ome_sha256 = _dynamic_ome(ome)
    with _client(tmp_path) as client:
        authorization = _desktop_authorization(client)
        created = client.post(
            "/api/v1/desktop/ome-ingests",
            headers=authorization,
            json={
                "displayName": "Dynamic OME slide",
                "artifactRevisionId": "artifact-ome-dynamic",
                "omeLength": ome.stat().st_size,
                "omeSha256": ome_sha256,
                "profile": "ome-dynamic-v1",
                "width": 1024,
                "height": 1024,
                "downsample": 1.5,
                "jpegQuality": 75,
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert body["ingestMode"] == "ome_dynamic_v1"
        uploaded = client.patch(
            body["uploadUrl"],
            headers={**authorization, "Upload-Offset": "0"},
            content=ome.read_bytes(),
        )
        assert uploaded.status_code == 202

        deadline = time.monotonic() + 5
        current = uploaded
        while current.json()["status"] == "finalizing" and time.monotonic() < deadline:
            time.sleep(0.02)
            current = client.get(
                f"/api/v1/desktop/ingests/{body['id']}",
                headers=authorization,
            )
        assert current.json()["status"] == "ready_private"
        assert current.json()["slideSha256"] == ome_sha256
        slide_id = current.json()["slideId"]
        original_root = client.app.state.settings.data_root / "originals" / slide_id
        assert (original_root / "source.ome.tif").stat().st_size == ome.stat().st_size
        assert (original_root / "tile-index.json").is_file()
        tile_index = json.loads((original_root / "tile-index.json").read_bytes())
        assert tile_index["jpegQuality"] == 75
        assert tile_index["qualityProfile"] == "ome-dynamic-v1-q75"
        assert not (client.app.state.settings.data_root / "private" / slide_id).exists()
        with session_factory(client.app.state.settings)() as database:
            slide = database.get(Slide, slide_id)
            assert slide is not None
            assert slide.render_mode == "ome_dynamic"
            assert slide.source_bytes == ome.stat().st_size
            assert slide.derivative_bytes == 0
            assert slide.derivative_file_count == 0
        assert slide.slide_metadata["encoding"]["jpegQuality"] == 75

        desktop_descriptor = client.get(
            f"/api/v1/desktop/slides/{slide_id}/preview/slide.dzi",
            headers=authorization,
        )
        assert desktop_descriptor.status_code == 200
        assert b'Width="1024" Height="1024"' in desktop_descriptor.content
        desktop_tile = client.get(
            f"/api/v1/desktop/slides/{slide_id}/preview/slide_files/10/0_0.jpg",
            headers=authorization,
        )
        assert desktop_tile.status_code == 200
        with Image.open(io.BytesIO(desktop_tile.content)) as decoded:
            assert decoded.size == (512, 512)

        admin_descriptor = client.get(f"/api/v1/admin/slides/{slide_id}/preview/slide.dzi")
        assert admin_descriptor.status_code == 200
        assert admin_descriptor.content == desktop_descriptor.content
        assert (
            client.get(
                f"/api/v1/admin/slides/{slide_id}/preview/source.ome.tif",
                headers={"Range": "bytes=0-31"},
            ).status_code
            == 404
        )


def test_desktop_ome_ingest_rejects_non_negotiated_jpeg_quality(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        rejected = client.post(
            "/api/v1/desktop/ome-ingests",
            headers=_desktop_authorization(client),
            json={
                "displayName": "Wrong quality",
                "artifactRevisionId": "artifact-wrong-quality",
                "omeLength": 1,
                "omeSha256": "a" * 64,
                "profile": "ome-dynamic-v1",
                "width": 1,
                "height": 1,
                "downsample": 1,
                "jpegQuality": 80,
            },
        )
        assert rejected.status_code == 422


def test_desktop_can_cancel_only_an_incomplete_ome_ingest(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        authorization = _desktop_authorization(client)
        capabilities = client.get("/api/v1/desktop/capabilities", headers=authorization).json()
        assert capabilities["resultSchemas"] == ["pathlab-private-results/v1"]
        assert capabilities["maxResultBytes"] > 0
        created = client.post(
            "/api/v1/desktop/ome-ingests",
            headers=authorization,
            json={
                "displayName": "Cancelled OME slide",
                "artifactRevisionId": "artifact-cancelled",
                "omeLength": 1024,
                "omeSha256": "a" * 64,
                "profile": "ome-dynamic-v1",
                "width": 1024,
                "height": 1024,
                "downsample": 1,
                "jpegQuality": 75,
            },
        )
        assert created.status_code == 201
        ingest_id = created.json()["id"]
        partial = client.patch(
            created.json()["uploadUrl"],
            headers={**authorization, "Upload-Offset": "0"},
            content=b"partial",
        )
        assert partial.status_code == 202
        assert partial.json()["status"] == "uploading"

        cancelled = client.delete(f"/api/v2/desktop/ingests/{ingest_id}", headers=authorization)
        assert cancelled.status_code == 204
        assert client.head(created.json()["uploadUrl"], headers=authorization).status_code == 404

        with session_factory(client.app.state.settings)() as database:
            ingest = database.get(DesktopIngest, ingest_id)
            assert ingest is not None
            assert ingest.status == "cancelled"


def test_private_result_bundle_applies_objects_and_measurements_atomically(
    tmp_path: Path,
) -> None:
    slide_sha = "b" * 64
    stream = io.BytesIO()
    documents = {
        "manifest.json": json.dumps(
            {
                "schema": "pathlab-private-results/v1",
                "artifactRevisionId": "revision-1",
                "slideSha256": slide_sha,
            }
        ).encode(),
        "runs.ndjson": b'{"id":"run-1","status":"complete","provenance":{"tool":"Forge"}}\n',
        "objects.ndjson": (
            b'{"id":"object-1","runId":"run-1","type":"annotation",'
            b'"geometry":{"type":"point","x":10,"y":20},"style":{"color":"#f00"}}\n'
        ),
        "measurements.ndjson": (b'{"objectId":"object-1","name":"x","value":10,"unit":"px"}\n'),
        "evidence.json": json.dumps(_signed_evidence(slide_sha, "revision-1")).encode(),
    }
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, payload in documents.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    bundle = stream.getvalue()
    bundle_sha = hashlib.sha256(bundle).hexdigest()

    with _client(tmp_path) as client:
        authorization = _desktop_authorization(client)
        with session_factory(client.app.state.settings)() as database:
            slide = Slide(
                display_name="Result slide",
                original_filename="result.ome.tif",
                source_bytes=100,
                sha256=slide_sha,
                state=SlideState.READY_PRIVATE,
                privacy_status="private",
                slide_metadata={"width": 100, "height": 100},
            )
            database.add(slide)
            database.commit()
            slide_id = slide.id
        created = client.post(
            f"/api/v2/desktop/slides/{slide_id}/result-deliveries",
            headers=authorization,
            json={
                "artifactRevisionId": "revision-1",
                "slideSha256": slide_sha,
                "payloadLength": len(bundle),
                "payloadSha256": bundle_sha,
                "schema": "pathlab-private-results/v1",
            },
        )
        assert created.status_code == 201
        delivered = client.patch(
            created.json()["uploadUrl"],
            headers={**authorization, "Upload-Offset": "0"},
            content=bundle,
        )
        assert delivered.status_code == 202
        assert delivered.json()["status"] == "complete"
        with session_factory(client.app.state.settings)() as database:
            assert len(list(database.scalars(select(AnalysisRun)))) == 1
            assert len(list(database.scalars(select(PathObjectMetadata)))) == 1
            assert len(list(database.scalars(select(PathObjectMeasurement)))) == 1
            assert database.scalar(select(PathObjectMetadata)).hidden is False
            evidence = database.scalar(select(EvidenceBundle))
            assert evidence is not None
            assert evidence.slide_id == slide_id
            assert evidence.manifest_sha256 == evidence.manifest["manifestSha256"]
            assert evidence.reviewed_at is None


def test_desktop_ome_kill_switch_removes_capability_and_rejects_ingest(
    tmp_path: Path,
) -> None:
    with _client(tmp_path, ome_dynamic_enabled=False) as client:
        authorization = _desktop_authorization(client)
        capabilities = client.get("/api/v1/desktop/capabilities", headers=authorization)
        assert capabilities.status_code == 200
        assert capabilities.json()["ingestModes"] == ["prepared-v2"]
        assert capabilities.json()["omeProfiles"] == []

        rejected = client.post(
            "/api/v1/desktop/ome-ingests",
            headers=authorization,
            json={
                "displayName": "Disabled direct OME",
                "artifactRevisionId": "artifact-disabled",
                "omeLength": 1,
                "omeSha256": "a" * 64,
                "profile": "ome-dynamic-v1",
                "width": 1,
                "height": 1,
                "downsample": 1,
                "jpegQuality": 75,
            },
        )
        assert _has_error(rejected, 409, "OME_DYNAMIC_DISABLED")


def test_desktop_annotations_sync_only_ready_private_and_merge_disjoint_changes(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        pairing = client.post(
            "/api/v1/desktop/pairings",
            json={"deviceName": "PathLab Forge annotation test"},
        ).json()
        assert (
            client.post(
                "/api/v1/desktop/pairings/approve",
                headers={"X-CSRF-Token": csrf},
                json={"userCode": pairing["userCode"]},
            ).status_code
            == 204
        )
        exchanged = client.post(
            "/api/v1/desktop/pairings/exchange",
            json={
                "deviceCode": pairing["deviceCode"],
                "deviceSecret": pairing["deviceSecret"],
            },
        )
        authorization = {"Authorization": f"Bearer {exchanged.json()['accessToken']}"}
        settings = client.app.state.settings
        with session_factory(settings)() as database:
            slide = Slide(
                display_name="Prepared desktop slide",
                original_filename="prepared.plslide",
                source_bytes=100,
                state=SlideState.READY_PRIVATE,
                privacy_status="private",
                slide_metadata={
                    "width": 1000,
                    "height": 500,
                    "physicalSizeX": 0.25,
                    "physicalSizeY": 0.25,
                    "physicalSizeUnit": "µm",
                },
            )
            database.add(slide)
            database.commit()
            database.refresh(slide)
            slide_id = slide.id

        empty = client.get(
            f"/api/v1/desktop/slides/{slide_id}/annotations",
            headers=authorization,
        )
        assert empty.status_code == 200
        assert empty.json()["total"] == 0

        layer_id = str(uuid.uuid4())
        first_id = str(uuid.uuid4())
        first = client.post(
            f"/api/v1/desktop/slides/{slide_id}/annotations/batch",
            headers=authorization,
            json={
                "mutationId": str(uuid.uuid4()),
                "baseVersion": 0,
                "ensureLayer": {
                    "id": layer_id,
                    "name": "Layer 1",
                    "sortOrder": 0,
                    "visible": True,
                    "locked": False,
                    "opacity": 1.0,
                },
                "operations": [
                    {
                        "type": "create",
                        "item": {
                            "id": first_id,
                            "layerId": layer_id,
                            "geometry": {"type": "point", "x": 10.0, "y": 20.0},
                        },
                    }
                ],
            },
        )
        assert first.status_code == 200
        assert first.json()["autoMerged"] is False

        disjoint = client.post(
            f"/api/v1/desktop/slides/{slide_id}/annotations/batch",
            headers=authorization,
            json={
                "mutationId": str(uuid.uuid4()),
                "baseVersion": 0,
                "operations": [
                    {
                        "type": "create",
                        "item": {
                            "id": str(uuid.uuid4()),
                            "layerId": layer_id,
                            "geometry": {"type": "point", "x": 30.0, "y": 40.0},
                        },
                    }
                ],
            },
        )
        assert disjoint.status_code == 200
        assert disjoint.json()["autoMerged"] is True

        conflict = client.post(
            f"/api/v1/desktop/slides/{slide_id}/annotations/batch",
            headers=authorization,
            json={
                "mutationId": str(uuid.uuid4()),
                "baseVersion": 0,
                "operations": [
                    {
                        "type": "delete",
                        "id": first_id,
                        "version": 99,
                    }
                ],
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "ANNOTATION_CONFLICT"
        assert conflict.json()["detail"]["currentVersion"] == 2
        persisted = client.get(
            f"/api/v1/desktop/slides/{slide_id}/annotations",
            headers=authorization,
        ).json()
        assert persisted["total"] == 2
        assert persisted["layers"][0]["visible"] is True


def test_password_route_handlers_are_synchronous(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        for path in ("/api/v1/auth/password", "/api/v1/auth/password/recover"):
            endpoints = [
                route.endpoint
                for route in client.app.routes
                if getattr(route, "path", None) == path
                and "POST" in getattr(route, "methods", set())
            ]
            if len(endpoints) != 1:
                pytest.fail("Password route endpoint was not registered exactly once")
            if inspect.iscoroutinefunction(endpoints[0]):
                pytest.fail("Password route handler performs blocking work on the event loop")


def test_password_openapi_documents_camel_case_request_bodies(tmp_path: Path) -> None:
    expected_properties = {
        "/api/v1/auth/password": {"currentPassword", "newPassword"},
        "/api/v1/auth/password/recover": {"username", "recoveryCode", "newPassword"},
    }
    with _client(tmp_path) as client:
        document = client.get("/openapi.json").json()
        for path, expected in expected_properties.items():
            request_body = document["paths"][path]["post"].get("requestBody")
            if request_body is None:
                pytest.fail("Password route OpenAPI omitted its request body")
            schema = request_body["content"]["application/json"]["schema"]
            if request_body.get("required") is not True:
                pytest.fail("Password route OpenAPI did not require its request body")
            if set(schema.get("properties", {})) != expected:
                pytest.fail("Password route OpenAPI exposed the wrong request properties")
            if set(schema.get("required", [])) != expected:
                pytest.fail("Password route OpenAPI exposed the wrong required properties")


def test_password_change_requires_csrf_and_revokes_sessions(tmp_path: Path) -> None:
    with _client(tmp_path) as client, TestClient(client.app) as other_session:
        unauthenticated = client.post(
            "/api/v1/auth/password",
            json={
                "currentPassword": "correct horse battery",
                "newPassword": "new correct horse battery",
            },
        )
        assert unauthenticated.status_code == 401

        csrf = _login(client)
        _login(other_session)
        denied = client.post(
            "/api/v1/auth/password",
            json={
                "currentPassword": "correct horse battery",
                "newPassword": "new correct horse battery",
            },
        )
        assert denied.status_code == 403

        changed = client.post(
            "/api/v1/auth/password",
            headers={"X-CSRF-Token": csrf},
            json={
                "currentPassword": "correct horse battery",
                "newPassword": "new correct horse battery",
            },
        )
        assert changed.status_code == 204
        changed_cookie = changed.headers["set-cookie"]
        if "pathlab_session=" not in changed_cookie or "Max-Age=0" not in changed_cookie:
            pytest.fail("Password change did not expire the session cookie")
        assert client.get("/api/v1/admin/slides").status_code == 401
        assert other_session.get("/api/v1/admin/slides").status_code == 401
        old_login = client.post(
            "/api/v1/auth/session",
            json={"username": "admin", "password": "correct horse battery"},
        )
        assert old_login.status_code == 401
        new_login = client.post(
            "/api/v1/auth/session",
            json={"username": "admin", "password": "new correct horse battery"},
        )
        assert new_login.status_code == 201


def test_password_change_revokes_old_desktop_bearer_and_allows_new_pairing(
    tmp_path: Path,
) -> None:
    replacement = "new correct horse battery"
    with _client(tmp_path) as client:
        old_authorization = _desktop_authorization(client)
        csrf = _login(client)

        changed = client.post(
            "/api/v1/auth/password",
            headers={"X-CSRF-Token": csrf},
            json={
                "currentPassword": "correct horse battery",
                "newPassword": replacement,
            },
        )

        assert changed.status_code == 204
        assert _has_error(
            client.get("/api/v1/desktop/credential", headers=old_authorization),
            401,
            "DESKTOP_CREDENTIAL_INVALID",
        )
        new_authorization = _desktop_authorization(client, replacement)
        assert client.get(
            "/api/v1/desktop/credential", headers=new_authorization
        ).status_code == 200


def test_password_change_returns_exact_errors_for_invalid_inputs(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        headers = {"X-CSRF-Token": csrf}
        wrong_current = client.post(
            "/api/v1/auth/password",
            headers=headers,
            json={
                "currentPassword": "incorrect password",
                "newPassword": "new correct horse battery",
            },
        )
        reused_password = client.post(
            "/api/v1/auth/password",
            headers=headers,
            json={
                "currentPassword": "correct horse battery",
                "newPassword": "correct horse battery",
            },
        )
        weak_password = client.post(
            "/api/v1/auth/password",
            headers=headers,
            json={"currentPassword": "correct horse battery", "newPassword": "short"},
        )
        oversized_password = client.post(
            "/api/v1/auth/password",
            headers=headers,
            json={"currentPassword": "correct horse battery", "newPassword": "x" * 129},
        )
        empty_current = client.post(
            "/api/v1/auth/password",
            headers=headers,
            json={"currentPassword": "", "newPassword": "new correct horse battery"},
        )

        if not _has_error(wrong_current, 400, "CURRENT_PASSWORD_INVALID"):
            pytest.fail("Wrong current password did not use the stable current-password error")
        if not _has_error(reused_password, 400, "PASSWORD_REUSE"):
            pytest.fail("Reused password did not use the stable reuse error")
        if not _has_error(weak_password, 400, "INVALID_PASSWORD"):
            pytest.fail("Weak password change did not use the stable password error")
        if not _has_error(oversized_password, 400, "INVALID_PASSWORD"):
            pytest.fail("Oversized password change did not use the stable password error")
        if not _has_error(empty_current, 400, "CURRENT_PASSWORD_INVALID"):
            pytest.fail("Empty current password did not use the stable current-password error")


def test_password_change_checks_session_and_csrf_before_parsing_json(tmp_path: Path) -> None:
    invalid_json = b'{"currentPassword":'
    headers = {"Content-Type": "application/json"}
    with _client(tmp_path) as client:
        unauthenticated = client.post(
            "/api/v1/auth/password", headers=headers, content=invalid_json
        )
        if not _has_error(unauthenticated, 401, "AUTH_REQUIRED"):
            pytest.fail("Malformed password change did not require authentication first")

        csrf = _login(client)
        missing_csrf = client.post("/api/v1/auth/password", headers=headers, content=invalid_json)
        if not _has_error(missing_csrf, 403, "CSRF_INVALID"):
            pytest.fail("Malformed password change did not require CSRF first")

        authenticated_headers = {**headers, "X-CSRF-Token": csrf}
        malformed = client.post(
            "/api/v1/auth/password", headers=authenticated_headers, content=invalid_json
        )
        if not _has_error(malformed, 400, "INVALID_PASSWORD"):
            pytest.fail("Malformed password change did not use the stable password error")


def test_password_change_invalid_shapes_use_stable_error(tmp_path: Path) -> None:
    invalid_payloads = [
        {},
        {"currentPassword": None, "newPassword": None},
        {"currentPassword": [], "newPassword": {}},
    ]
    with _client(tmp_path) as client:
        csrf = _login(client)
        headers = {"X-CSRF-Token": csrf}
        for payload in invalid_payloads:
            response = client.post("/api/v1/auth/password", headers=headers, json=payload)
            if not _has_error(response, 400, "INVALID_PASSWORD"):
                pytest.fail("Invalid password-change shape did not use the stable password error")


def test_password_change_accepts_unicode_policy_boundaries(tmp_path: Path) -> None:
    minimum_password = "pässwörd安全12"
    maximum_password = "密" * 128
    if len(minimum_password) != 12 or len(maximum_password) != 128:
        pytest.fail("Password boundary fixture has the wrong character length")

    with _client(tmp_path / "minimum") as minimum_client:
        csrf = _login(minimum_client)
        changed = minimum_client.post(
            "/api/v1/auth/password",
            headers={"X-CSRF-Token": csrf},
            json={
                "currentPassword": "correct horse battery",
                "newPassword": minimum_password,
            },
        )
        assert changed.status_code == 204
        accepted = minimum_client.post(
            "/api/v1/auth/session",
            json={"username": "admin", "password": minimum_password},
        )
        assert accepted.status_code == 201

    with _client(tmp_path / "maximum") as maximum_client:
        csrf = _login(maximum_client)
        changed = maximum_client.post(
            "/api/v1/auth/password",
            headers={"X-CSRF-Token": csrf},
            json={
                "currentPassword": "correct horse battery",
                "newPassword": maximum_password,
            },
        )
        assert changed.status_code == 204
        accepted = maximum_client.post(
            "/api/v1/auth/session",
            json={"username": "admin", "password": maximum_password},
        )
        assert accepted.status_code == 201


def test_password_recovery_malformed_json_uses_generic_error(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.post(
            "/api/v1/auth/password/recover",
            headers={"Content-Type": "application/json"},
            content=b'{"username":',
        )
        if not _has_error(response, 400, "INVALID_RECOVERY_CODE"):
            pytest.fail("Malformed recovery JSON did not use the generic recovery error")


def test_password_recovery_invalid_shapes_use_generic_error(tmp_path: Path) -> None:
    invalid_payloads = [
        {},
        {"username": None, "recoveryCode": None, "newPassword": None},
        {"username": [], "recoveryCode": {}, "newPassword": 1},
    ]
    with _client(tmp_path) as client:
        for payload in invalid_payloads:
            response = client.post("/api/v1/auth/password/recover", json=payload)
            if not _has_error(response, 400, "INVALID_RECOVERY_CODE"):
                pytest.fail("Invalid recovery shape did not use the generic recovery error")


def test_forgot_password_uses_generic_single_use_error_and_expires_cookie(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        _login(client)
        settings = client.app.state.settings
        with session_factory(settings)() as database:
            user = database.scalar(select(User).where(User.username == "admin"))
            assert user is not None
            code = issue_recovery_code(database, user)
            database.commit()

        reset = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "admin",
                "recoveryCode": code,
                "newPassword": "new correct horse battery",
            },
        )
        assert reset.status_code == 204
        reset_cookie = reset.headers["set-cookie"]
        if "pathlab_session=" not in reset_cookie or "Max-Age=0" not in reset_cookie:
            pytest.fail("Password recovery did not expire the session cookie")
        assert client.get("/api/v1/admin/slides").status_code == 401

        reused = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "admin",
                "recoveryCode": code,
                "newPassword": "another correct password",
            },
        )
        unknown = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "missing",
                "recoveryCode": code,
                "newPassword": "another correct password",
            },
        )
        if not _has_error(reused, 400, "INVALID_RECOVERY_CODE"):
            pytest.fail("Reused recovery code did not use the generic recovery error")
        if not _has_error(unknown, 400, "INVALID_RECOVERY_CODE"):
            pytest.fail("Unknown recovery user did not use the generic recovery error")


def test_password_recovery_revokes_old_desktop_bearer_and_allows_new_pairing(
    tmp_path: Path,
) -> None:
    replacement = "recovered correct horse battery"
    with _client(tmp_path) as client:
        old_authorization = _desktop_authorization(client)
        with session_factory(client.app.state.settings)() as database:
            user = database.scalar(select(User).where(User.username == "admin"))
            assert user is not None
            code = issue_recovery_code(database, user)
            database.commit()

        recovered = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "admin",
                "recoveryCode": code,
                "newPassword": replacement,
            },
        )

        assert recovered.status_code == 204
        assert _has_error(
            client.get("/api/v1/desktop/credential", headers=old_authorization),
            401,
            "DESKTOP_CREDENTIAL_INVALID",
        )
        new_authorization = _desktop_authorization(client, replacement)
        assert client.get(
            "/api/v1/desktop/credential", headers=new_authorization
        ).status_code == 200


def test_cli_password_reset_revokes_old_desktop_bearer_and_allows_new_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replacement = "CLI replacement password"
    with _client(tmp_path) as client:
        old_authorization = _desktop_authorization(client)
        settings = client.app.state.settings
        monkeypatch.setenv("PATHLAB_DATABASE_URL", settings.database_url)
        monkeypatch.setenv("PATHLAB_DATA_ROOT", str(settings.data_root))
        monkeypatch.setattr("sys.stdin", io.StringIO(f"{replacement}\n"))
        monkeypatch.setattr(
            "sys.argv",
            ["pathlab-admin", "reset-password", "--username", "admin", "--password-stdin"],
        )
        cli_main()

        assert _has_error(
            client.get("/api/v1/desktop/credential", headers=old_authorization),
            401,
            "DESKTOP_CREDENTIAL_INVALID",
        )
        new_authorization = _desktop_authorization(client, replacement)
        assert client.get(
            "/api/v1/desktop/credential", headers=new_authorization
        ).status_code == 200


def test_recovery_rejects_invalid_password_without_consuming_code(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        settings = client.app.state.settings
        with session_factory(settings)() as database:
            user = database.scalar(select(User).where(User.username == "admin"))
            assert user is not None
            code = issue_recovery_code(database, user)
            database.commit()

        weak_password = client.post(
            "/api/v1/auth/password/recover",
            json={"username": "admin", "recoveryCode": code, "newPassword": "short"},
        )
        oversized_password = client.post(
            "/api/v1/auth/password/recover",
            json={"username": "admin", "recoveryCode": code, "newPassword": "x" * 129},
        )
        if not _has_error(weak_password, 400, "INVALID_PASSWORD"):
            pytest.fail("Weak recovery password did not use the stable password error")
        if not _has_error(oversized_password, 400, "INVALID_PASSWORD"):
            pytest.fail("Oversized recovery password did not use the stable password error")

        recovered = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "admin",
                "recoveryCode": code,
                "newPassword": "new correct horse battery",
            },
        )
        assert recovered.status_code == 204


def test_recovery_password_validation_does_not_reveal_code_validity(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        with session_factory(client.app.state.settings)() as database:
            user = database.scalar(select(User).where(User.username == "admin"))
            assert user is not None
            code = issue_recovery_code(database, user)
            database.commit()
        responses = [
            client.post(
                "/api/v1/auth/password/recover",
                json={"username": "admin", "recoveryCode": candidate, "newPassword": "short"},
            )
            for candidate in ("wrong-code", code)
        ]
        assert [response.status_code for response in responses] == [400, 400]
        assert responses[0].json() == responses[1].json()
        assert _has_error(responses[0], 400, "INVALID_PASSWORD")


def test_recovery_throttle_is_shared_across_api_workers(tmp_path: Path) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'shared.sqlite3'}",
        data_root=tmp_path / "data",
        secret_key="test-secret-that-is-long-enough",
        secure_cookies=False,
    )
    create_schema(settings)
    with session_factory(settings)() as database:
        database.add(User(username="admin", password_hash=hash_password("correct horse battery")))
        database.commit()

    with (
        TestClient(create_app(settings)) as worker_one,
        TestClient(create_app(settings)) as worker_two,
    ):
        payload = {
            "username": "admin",
            "recoveryCode": "wrong",
            "newPassword": "new correct horse battery",
        }
        for index in range(5):
            worker = worker_one if index % 2 == 0 else worker_two
            response = worker.post("/api/v1/auth/password/recover", json=payload)
            if not _has_error(response, 400, "INVALID_RECOVERY_CODE"):
                pytest.fail("Invalid recovery attempt did not use the generic recovery error")
        throttled = worker_two.post("/api/v1/auth/password/recover", json=payload)
        if not _has_error(throttled, 429, "AUTH_THROTTLED"):
            pytest.fail("Recovery throttle did not use the stable throttle error")


def test_recovery_fields_are_bounded_without_distinguishing_credentials(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        too_long_username = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "u" * 101,
                "recoveryCode": "wrong",
                "newPassword": "valid replacement password",
            },
        )
        too_long_code = client.post(
            "/api/v1/auth/password/recover",
            json={
                "username": "admin",
                "recoveryCode": "c" * 257,
                "newPassword": "valid replacement password",
            },
        )
        if not _has_error(too_long_username, 400, "INVALID_RECOVERY_CODE"):
            pytest.fail("Oversized recovery username leaked validation detail")
        if not _has_error(too_long_code, 400, "INVALID_RECOVERY_CODE"):
            pytest.fail("Oversized recovery code leaked validation detail")


def test_password_routes_reject_bodies_over_four_kibibytes(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.post(
            "/api/v1/auth/password/recover",
            content=b"{" + b" " * 4096 + b"}",
            headers={"Content-Type": "application/json"},
        )
        if not _has_error(response, 413, "REQUEST_TOO_LARGE"):
            pytest.fail("Oversized recovery body was not rejected before JSON validation")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/auth/session"),
        ("DELETE", "/api/v1/auth/session"),
        ("POST", "/api/v1/auth/password"),
        ("POST", "/api/v1/auth/password/recover"),
    ],
)
def test_auth_body_limit_rejects_oversized_content_length_without_receiving(
    tmp_path: Path, method: str, path: str
) -> None:
    app = create_app(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'content-length.sqlite3'}",
            data_root=tmp_path / "data",
        )
    )
    receive_calls = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"never-read", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-length", b"4097"), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))

    assert receive_calls == 0
    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == {"detail": {"code": "REQUEST_TOO_LARGE"}}


def test_chunked_auth_body_limit_stops_receiving_after_cap_is_crossed(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'chunked.sqlite3'}",
            data_root=tmp_path / "data",
        )
    )
    chunks = iter(
        [
            {"type": "http.request", "body": b"{" + b" " * 4095, "more_body": True},
            {"type": "http.request", "body": b"x", "more_body": True},
            {"type": "http.request", "body": b"must-not-be-consumed", "more_body": False},
        ]
    )
    receive_calls = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return next(chunks)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    path = "/api/v1/auth/session"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))

    assert receive_calls == 2
    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == {"detail": {"code": "REQUEST_TOO_LARGE"}}


@pytest.mark.parametrize(
    ("path", "declared_length"),
    [
        (
            "/api/v2/admin/annotations/slides/slide-1/batch",
            256 * 1024 + 1,
        ),
        (
            "/api/v2/admin/annotations/slides/slide-1/import",
            8 * 1024 * 1024 + 1,
        ),
    ],
)
def test_annotation_body_limits_reject_declared_oversize_without_receiving(
    tmp_path: Path,
    path: str,
    declared_length: int,
) -> None:
    app = create_app(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'annotation-limit.sqlite3'}",
            data_root=tmp_path / "data",
        )
    )
    receive_calls = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"never-read", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"content-length", str(declared_length).encode()),
            (b"content-type", b"application/json"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))

    assert receive_calls == 0
    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == {"detail": {"code": "REQUEST_TOO_LARGE"}}


def test_chunked_annotation_body_limit_stops_at_256_kibibytes(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'annotation-chunked.sqlite3'}",
            data_root=tmp_path / "data",
        )
    )
    chunks = iter(
        [
            {
                "type": "http.request",
                "body": b"x" * (128 * 1024),
                "more_body": True,
            },
            {
                "type": "http.request",
                "body": b"x" * (128 * 1024 + 1),
                "more_body": True,
            },
            {
                "type": "http.request",
                "body": b"must-not-be-consumed",
                "more_body": False,
            },
        ]
    )
    receive_calls = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return next(chunks)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    path = "/api/v2/admin/annotations/slides/slide-1/batch"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))

    assert receive_calls == 2
    assert sent[0]["status"] == 413
    assert json.loads(sent[1]["body"]) == {"detail": {"code": "REQUEST_TOO_LARGE"}}


def test_legacy_long_password_can_login_and_migrate_via_password_change(tmp_path: Path) -> None:
    legacy_password = "legacy-" + "x" * 193
    replacement = "new correct horse battery"
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'legacy.sqlite3'}",
        data_root=tmp_path / "data",
        secret_key="test-secret-that-is-long-enough",
        secure_cookies=False,
    )
    create_schema(settings)
    with session_factory(settings)() as database:
        database.add(User(username="admin", password_hash=PasswordHasher().hash(legacy_password)))
        database.commit()

    with TestClient(create_app(settings)) as client:
        logged_in = client.post(
            "/api/v1/auth/session", json={"username": "admin", "password": legacy_password}
        )
        assert logged_in.status_code == 201
        changed = client.post(
            "/api/v1/auth/password",
            headers={"X-CSRF-Token": logged_in.json()["csrfToken"]},
            json={"currentPassword": legacy_password, "newPassword": replacement},
        )
        assert changed.status_code == 204
        assert (
            client.post(
                "/api/v1/auth/session", json={"username": "admin", "password": replacement}
            ).status_code
            == 201
        )


def test_slide_lifecycle_and_public_metadata(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        created = client.post(
            "/api/v1/admin/slides",
            headers={"X-CSRF-Token": csrf},
            json={
                "displayName": "HER2 control",
                "filename": "private-name.ome.tif",
                "length": 4096,
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert body["slide"]["state"] == "uploading"
        assert "private-name" not in body["uploadUrl"]
        assert body["uploadToken"]

        slide_id = body["slide"]["id"]
        assert client.get("/api/v1/admin/slides").json()[0]["id"] == slide_id
        assert client.get(f"/api/v1/public/slides/{body['slide']['publicId']}").status_code == 404


def test_completed_tus_upload_is_signature_checked_and_queued(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        settings = client.app.state.settings
        upload = settings.tus_internal_upload_dir / "tus-upload"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"II*\x00" + b"payload")
        created = client.post(
            "/api/v1/admin/slides",
            headers={"X-CSRF-Token": csrf},
            json={"displayName": "Test", "filename": "x.ome.tif", "length": upload.stat().st_size},
        ).json()
        completed = client.post(
            "/api/v1/internal/uploads/complete",
            json={
                "token": created["uploadToken"],
                "path": str(upload),
                "length": upload.stat().st_size,
            },
        )
        assert completed.status_code == 202
        slides = client.get("/api/v1/admin/slides").json()
        assert slides[0]["state"] == "queued"


def test_tusd_hooks_authorize_and_finalize_reserved_upload(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        settings = client.app.state.settings
        upload = settings.tus_internal_upload_dir / "hook-upload"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"MM\x00*" + b"payload")
        created = client.post(
            "/api/v1/admin/slides",
            headers={"X-CSRF-Token": csrf},
            json={"displayName": "Hook", "filename": "x.ome.tif", "length": upload.stat().st_size},
        ).json()
        upload_info = {
            "Size": upload.stat().st_size,
            "Offset": upload.stat().st_size,
            "MetaData": {"uploadToken": created["uploadToken"]},
            "Storage": {"Path": str(upload)},
        }
        authorized = client.post(
            "/api/v1/internal/tus/hooks",
            json={"Type": "pre-create", "Event": {"Upload": upload_info}},
        )
        assert authorized.json()["RejectUpload"] is False
        with session_factory(settings)() as database:
            reserved = database.get(Slide, created["slide"]["id"])
            reserved.trashed_at = datetime.now(UTC)
            database.commit()
        trashed_finish = client.post(
            "/api/v1/internal/tus/hooks",
            json={"Type": "post-finish", "Event": {"Upload": upload_info}},
        )
        assert trashed_finish.status_code == 500
        assert trashed_finish.json()["detail"]["code"] == "TUS_FINALIZE_FAILED"
        assert upload.exists()
        with session_factory(settings)() as database:
            reserved = database.get(Slide, created["slide"]["id"])
            reserved.trashed_at = None
            database.commit()
        finished = client.post(
            "/api/v1/internal/tus/hooks",
            json={"Type": "post-finish", "Event": {"Upload": upload_info}},
        )
        assert finished.status_code == 200
        repeated = client.post(
            "/api/v1/internal/tus/hooks",
            json={"Type": "post-finish", "Event": {"Upload": upload_info}},
        )
        assert repeated.status_code == 200
        with session_factory(settings)() as database:
            assert len(database.scalars(select(Job)).all()) == 1
        assert client.get("/api/v1/admin/slides").json()[0]["state"] == "queued"


def test_upload_commit_failure_preserves_spool_for_retry(tmp_path: Path, monkeypatch) -> None:
    from sqlalchemy.orm import Session as DatabaseSession

    with _client(tmp_path) as client:
        csrf = _login(client)
        settings = client.app.state.settings
        upload = settings.tus_internal_upload_dir / "commit-retry"
        upload.parent.mkdir(parents=True, exist_ok=True)
        original = b"II*\x00payload"
        upload.write_bytes(original)
        created = client.post(
            "/api/v1/admin/slides", headers={"X-CSRF-Token": csrf},
            json={"displayName": "Retry", "filename": "x.ome.tif", "length": len(original)},
        ).json()
        payload = {"token": created["uploadToken"], "path": str(upload), "length": len(original)}
        original_commit = DatabaseSession.commit

        def fail_commit(_database):
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(DatabaseSession, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            client.post("/api/v1/internal/uploads/complete", json=payload)
        assert upload.read_bytes() == original
        monkeypatch.setattr(DatabaseSession, "commit", original_commit)
        with session_factory(settings)() as database:
            assert database.get(Slide, created["slide"]["id"]).state is SlideState.UPLOADING
            assert not database.scalars(select(Job)).all()
        assert client.post("/api/v1/internal/uploads/complete", json=payload).status_code == 202
        assert not upload.exists()


def test_upload_token_renewal_preserves_reservation_and_authorization(tmp_path: Path) -> None:
    from datetime import timedelta

    from wsi_viewer.security import UploadGrant, issue_upload_token

    with _client(tmp_path) as client:
        assert client.post("/api/v1/admin/slides/missing/upload-token").status_code == 401
        csrf = _login(client)
        headers = {"X-CSRF-Token": csrf}
        created = client.post(
            "/api/v1/admin/slides", headers=headers,
            json={"displayName": "Renew", "filename": "x.ome.tif", "length": 10},
        ).json()
        settings = client.app.state.settings
        slide_id = created["slide"]["id"]
        endpoint = f"/api/v1/admin/slides/{slide_id}/upload-token"
        expired = issue_upload_token(
            UploadGrant(slide_id, 10), settings.secret_key, ttl=timedelta(seconds=-1),
        )
        hook = {"Type": "pre-create", "Event": {"Upload": {
            "Size": 10, "MetaData": {"uploadToken": expired},
        }}}
        assert client.post("/api/v1/internal/tus/hooks", json=hook).json()["RejectUpload"]
        assert client.post(endpoint).status_code == 403
        renewed = client.post(endpoint, headers=headers)
        assert renewed.status_code == 200
        assert renewed.json()["slide"]["id"] == slide_id
        hook["Event"]["Upload"]["MetaData"]["uploadToken"] = renewed.json()["uploadToken"]
        assert not client.post("/api/v1/internal/tus/hooks", json=hook).json()["RejectUpload"]
        with session_factory(settings)() as database:
            slides = database.scalars(select(Slide)).all()
            assert len(slides) == 1
            assert slides[0].source_bytes == 10
            slides[0].state = SlideState.QUEUED
            database.commit()
        assert client.post(endpoint, headers=headers).status_code == 409


def test_cancel_reserved_upload_commits_state_and_job(tmp_path: Path, monkeypatch) -> None:
    from sqlalchemy.orm import Session as DatabaseSession

    with _client(tmp_path) as client:
        csrf = _login(client)
        headers = {"X-CSRF-Token": csrf}
        created = client.post(
            "/api/v1/admin/slides", headers=headers,
            json={"displayName": "Cancel", "filename": "x.ome.tif", "length": 10},
        ).json()
        slide_id = created["slide"]["id"]
        settings = client.app.state.settings
        original_commit = DatabaseSession.commit

        def fail_commit(_database):
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(DatabaseSession, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            client.delete(f"/api/v1/admin/slides/{slide_id}", headers=headers)
        monkeypatch.setattr(DatabaseSession, "commit", original_commit)
        with session_factory(settings)() as database:
            assert database.get(Slide, slide_id).state is SlideState.UPLOADING
            assert not database.scalars(select(Job)).all()

        assert client.delete(f"/api/v1/admin/slides/{slide_id}", headers=headers).status_code == 202
        with session_factory(settings)() as database:
            assert database.get(Slide, slide_id).state is SlideState.DELETING
            jobs = database.scalars(
                select(Job).where(Job.slide_id == slide_id, Job.kind == "delete")
            )
            assert jobs.one()
        renewed = client.post(f"/api/v1/admin/slides/{slide_id}/upload-token", headers=headers)
        assert renewed.status_code == 409


def test_completed_upload_persists_non_tiff_rejection(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        settings = client.app.state.settings
        upload = settings.tus_internal_upload_dir / "not-tiff"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(b"not a tiff")
        created = client.post(
            "/api/v1/admin/slides",
            headers={"X-CSRF-Token": csrf},
            json={"displayName": "Test", "filename": "x.ome.tif", "length": upload.stat().st_size},
        ).json()
        response = client.post(
            "/api/v1/internal/uploads/complete",
            json={
                "token": created["uploadToken"],
                "path": str(upload),
                "length": upload.stat().st_size,
            },
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_TIFF_SIGNATURE"
        slide = client.get(f"/api/v1/admin/slides/{created['slide']['id']}").json()
        assert slide["state"] == "failed"
        assert slide["errorCode"] == "INVALID_TIFF_SIGNATURE"
        for _ in range(2):
            hook = client.post("/api/v1/internal/tus/hooks", json={
                "Type": "post-finish", "Event": {"Upload": {
                    "Size": 10, "MetaData": {"uploadToken": created["uploadToken"]},
                    "Storage": {"Path": str(upload)},
                }},
            })
            assert hook.status_code == 200


def test_completed_upload_reduces_hook_path_to_a_safe_tus_id(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        outside = tmp_path / "outside-upload"
        outside.write_bytes(b"II*\x00" + b"private")
        created = client.post(
            "/api/v1/admin/slides",
            headers={"X-CSRF-Token": csrf},
            json={
                "displayName": "Outside",
                "filename": "x.ome.tif",
                "length": outside.stat().st_size,
            },
        ).json()

        response = client.post(
            "/api/v1/internal/uploads/complete",
            json={
                "token": created["uploadToken"],
                "path": str(outside),
                "length": outside.stat().st_size,
            },
        )

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "INVALID_UPLOAD_PATH"
        assert outside.read_bytes() == b"II*\x00" + b"private"
        assert client.get("/api/v1/admin/slides").json()[0]["state"] == "uploading"


def test_private_preview_publish_and_delete_lifecycle(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        csrf = _login(client)
        settings = client.app.state.settings
        with session_factory(settings)() as database:
            slide = Slide(
                display_name="Preview slide",
                original_filename="private.ome.tif",
                source_bytes=100,
                state=SlideState.READY_PRIVATE,
                slide_metadata={"width": 48, "height": 32},
                thumbnail_filename="thumbnail.jpg",
            )
            database.add(slide)
            database.commit()
            slide_id, public_id = slide.id, slide.public_id
        derivative = settings.data_root / "private" / slide_id
        (derivative / "slide_files" / "0").mkdir(parents=True)
        (derivative / "slide.dzi").write_text("<Image />", encoding="utf-8")
        (derivative / "thumbnail.jpg").write_bytes(b"thumbnail")
        (derivative / "slide_files" / "0" / "0_0.jpeg").write_bytes(b"jpeg")

        preview = client.get(f"/api/v1/admin/slides/{slide_id}")
        assert preview.status_code == 200
        assert preview.json()["tileSource"].endswith("/slide.dzi")
        assert preview.json()["thumbnailUrl"].endswith("/preview/thumbnail.jpg")
        tile = client.get(f"/api/v1/admin/slides/{slide_id}/preview/slide_files/0/0_0.jpeg")
        assert tile.content == b"jpeg"

        published = client.post(
            f"/api/v1/admin/slides/{slide_id}/publish",
            headers={"X-CSRF-Token": csrf},
            json={"deidentifiedConfirmed": True},
        )
        assert published.status_code == 200
        assert client.get(f"/api/v1/public/slides/{public_id}").status_code == 200

        deleted = client.delete(f"/api/v1/admin/slides/{slide_id}", headers={"X-CSRF-Token": csrf})
        assert deleted.status_code == 202
        with session_factory(settings)() as database:
            assert database.query(Job).filter(Job.slide_id == slide_id, Job.kind == "delete").one()
