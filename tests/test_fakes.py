import httpx2


def test_comfy_extensions(comfy, tmp_path):
    server, url = comfy
    server.version = "0.48.0"
    server.classes = {"TestNode": {}}
    with httpx2.Client(base_url=url, trust_env=False) as client:
        assert client.get("/system_stats").json()["system"]["comfyui_version"] == "0.48.0"
        assert client.get("/object_info").json() == {"TestNode": {}}
        assert client.post("/free", json={"unload_models": True}).status_code == 200
        assert server.free_calls == [{"unload_models": True}]
        upload = client.post("/upload/image", files={"image": ("test.png", b"image")}, data={"subfolder": "mfd"})
        assert upload.json() == {"name": "test.png", "subfolder": "mfd", "type": "input"}
        assert (tmp_path / "input/mfd/test.png").read_bytes() == b"image"


def test_client_id_and_drop(comfy):
    server, url = comfy
    with httpx2.Client(base_url=url, trust_env=False) as client:
        pid = client.post("/prompt", json={
            "prompt": {"1": {}}, "extra_data": {"client_id": "job"},
        }).json()["prompt_id"]
        entry = client.get("/queue").json()["queue_running"][0]
        assert entry[3]["client_id"] == "job"
        server.jobs[pid]["deadline"] = 0
        assert client.get(f"/history/{pid}").json()[pid]["prompt"][3]["client_id"] == "job"
        assert client.post(f"/_fake/drop/{pid}").status_code == 200
        assert client.get(f"/history/{pid}").json() == {}
        assert client.get("/queue").json() == {"queue_running": [], "queue_pending": []}


def test_gateway_completion_and_failure(gateway):
    server, url = gateway
    request = {"model": "fake", "messages": [{"role": "user", "content": "hello"}]}
    with httpx2.Client(base_url=url, trust_env=False) as client:
        response = client.post("/v1/chat/completions", json=request)
        assert response.json()["choices"][0]["message"]["content"] == "hello"
        server.fail = True
        assert client.post("/v1/chat/completions", json=request).status_code == 500


def test_comfy_version_and_object_info_options(custom_comfy):
    _, url = custom_comfy
    with httpx2.Client(base_url=url, trust_env=False) as client:
        assert client.get("/system_stats").json()["system"]["comfyui_version"] == "0.48.0"
        assert set(client.get("/object_info").json()) == {"CustomNode"}


def test_gateway_delay(gateway):
    import time

    server, url = gateway
    server.delay = 0.05
    with httpx2.Client(base_url=url, trust_env=False) as client:
        start = time.monotonic()
        response = client.post("/v1/chat/completions", json={
            "model": "fake", "messages": [{"role": "user", "content": "hello"}],
        })
        assert response.status_code == 200
        assert time.monotonic() - start >= server.delay
