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
    response.raise_for_status()
    result = response.json()
    print(f"Imported {result['full_name']}; resume hash {result['resume_hash'][:16]}…")
    print("The profile and resume are stored locally in the private data folder.")


if __name__ == "__main__":
    main()
