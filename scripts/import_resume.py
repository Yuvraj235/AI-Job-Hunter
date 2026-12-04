"""Import the CV through the running API (needs an owner session token in JOB_HUNTER_API_TOKEN,
because importing changes the candidate profile), or directly into the database when the API is
not running. The dashboard's upload is the simpler route while the API is up."""

import os
from pathlib import Path

import httpx


def main() -> None:
    resume = Path("data/private/resumes/yuvraj_resume_2026.pdf")
    if not resume.is_file():
        raise FileNotFoundError(f"Resume file not found: {resume}")
    try:
        with resume.open("rb") as source:
            response = httpx.post(
                "http://127.0.0.1:8000/api/v1/profile/import",
                files={"file": (resume.name, source, "application/pdf")},
                headers={"Authorization": f"Bearer {os.getenv('JOB_HUNTER_API_TOKEN', '').strip()}"},
                timeout=60,
            )
    except httpx.ConnectError:
        from job_hunter.database import SessionLocal, init_db
        from job_hunter.resume_import import import_resume

        init_db()
        with SessionLocal() as session:
            profile = import_resume(resume, session)
            print(f"Imported {profile.full_name}; resume hash {profile.resume_hash[:16]}…")
            print(f"Private profile saved at {profile.resume_path}")
        return
    if response.status_code in {401, 403}:
        raise SystemExit(
            "The API needs the owner's session to import a CV. Upload it from the dashboard instead "
            "(sign in at http://localhost:8501)."
        )
    response.raise_for_status()
    result = response.json()
    print(f"Imported {result['full_name']}; resume hash {result['resume_hash'][:16]}…")
    print("The profile and resume are stored locally in the private data folder.")


if __name__ == "__main__":
    main()
