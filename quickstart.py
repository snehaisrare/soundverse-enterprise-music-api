import time
import uuid
import httpx

BASE_URL = "http://127.0.0.1:8000"

def main():
    email = f"dev_{uuid.uuid4().hex[:6]}@acme.com"
    print(f"1. Signing up new developer account ({email})...")
    with httpx.Client(base_url=BASE_URL, follow_redirects=True) as client:
        client.post("/signup", data={
            "org_name": "Quickstart Studio",
            "email": email,
            "password": "Password@123",
            "plan": "starter",
        })

        print("2. Generating a test API key (sk_test_...)...")
        res = client.post("/dashboard/keys", data={
            "name": "Quickstart Key",
            "mode": "test",
            "scopes": ["generations:read", "generations:write"],
        })
        secret_key = str(res.url).split("new_secret=")[1]
        print(f"   Key created: {secret_key[:14]}... (stored securely)")

    headers = {"Authorization": f"Bearer {secret_key}"}
    with httpx.Client(base_url=BASE_URL, headers=headers) as api:
        print("3. Requesting AI music generation...")
        gen_res = api.post(
            "/v1/generations",
            headers={"Idempotency-Key": f"idem_{uuid.uuid4().hex[:8]}"},
            json={
                "prompt": "uplifting acoustic pop for a travel vlog, warm guitars",
                "duration_sec": 30,
                "license": "royalty_free",
                "instrumental": True,
                "metadata": {"customer_ref": "vid_8812"},
            },
        )
        assert gen_res.status_code == 202, gen_res.text
        job = gen_res.json()
        job_id = job["id"]
        print(f"   Job queued: {job_id} (status={job['status']})")

        print("4. Polling until succeeded...")
        while True:
            poll = api.get(f"/v1/generations/{job_id}").json()
            if poll["status"] in ("succeeded", "failed", "canceled"):
                job = poll
                break
            time.sleep(0.3)

        print(f"   Done! Status: {job['status']}, Model: {job['model']}")
        audio_url = job["output"]["audio_url"]
        print(f"   Expiring Audio URL: {audio_url}")

        audio_file = httpx.get(audio_url)
        assert audio_file.status_code == 200
        print(f"   Downloaded {len(audio_file.content)} bytes of valid audio!")

        usage = api.get("/v1/usage").json()
        print(f"5. Current Usage: {usage['credits_used']} used / {usage['credits_remaining']} remaining")

if __name__ == "__main__":
    main()