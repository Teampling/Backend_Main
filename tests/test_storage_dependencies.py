from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.shared.storage.oci_object_storage import get_oci_object_storage_client


def test_non_storage_request_does_not_initialize_oci(monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("OCI credentials unavailable")

    monkeypatch.setattr("oci.object_storage.ObjectStorageClient", unavailable)
    app = FastAPI()

    @app.get("/")
    def read(storage=Depends(get_oci_object_storage_client)):
        return {"status": "ok"}

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/").status_code == 200
