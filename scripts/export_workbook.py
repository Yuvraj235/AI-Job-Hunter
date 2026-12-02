from job_hunter.config import get_settings
from job_hunter.database import SessionLocal, init_db
from job_hunter.workbook import export_workbook


def main() -> None:
    settings = get_settings()
    output = settings.private_data_dir / "reports" / "Yuvraj_AI_Job_Hunter.xlsx"
    init_db()
    with SessionLocal() as session:
        export_workbook(session, output)
    print(output)


if __name__ == "__main__":
    main()
