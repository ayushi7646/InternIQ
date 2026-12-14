"""Create an organisation, its first admin, demo recruiter + hiring manager and the sample jobs.

    python -m scripts.seed --org "Demo Org" --admin-email admin@example.com --password "<min 10 chars>"

Idempotent: existing users/jobs with the same email/title are left alone.
"""

import argparse
import asyncio
import json
from pathlib import Path

from sqlalchemy import select

from auth.security import hash_password
from core.config import get_settings
from db.models import Job, JobAssignment, Org, Role, User
from db.session import make_engine, make_sessionmaker
from screening.skills import canonical_skill

JOBS_DIR = Path(__file__).resolve().parent.parent / "data" / "jobs"


async def seed(org_name: str, admin_email: str, password: str, with_demo: bool) -> None:
    engine = make_engine(get_settings())
    maker = make_sessionmaker(engine)
    async with maker() as session:
        org = await session.scalar(select(Org).where(Org.name == org_name))
        if org is None:
            org = Org(name=org_name)
            session.add(org)
            await session.flush()

        async def user(email: str, role: Role) -> User:
            existing = await session.scalar(select(User).where(User.email == email.lower()))
            if existing:
                return existing
            created = User(org_id=org.id, email=email.lower(), password_hash=hash_password(password), role=role)
            session.add(created)
            await session.flush()
            print(f"created {role.value:<15} {email}")
            return created

        await user(admin_email, Role.ADMIN)
        if with_demo:
            recruiter = await user("recruiter@example.com", Role.RECRUITER)
            manager = await user("manager@example.com", Role.HIRING_MANAGER)
            for path in sorted(JOBS_DIR.glob("*.json")):
                spec = json.loads(path.read_text())
                job = await session.scalar(select(Job).where(Job.org_id == org.id, Job.title == spec["title"]))
                if job is None:
                    job = Job(org_id=org.id, created_by=recruiter.id, title=spec["title"],
                              description=spec["description"],
                              must_have=[canonical_skill(s) for s in spec["must_have"]],
                              nice_to_have=[canonical_skill(s) for s in spec["nice_to_have"]])
                    session.add(job)
                    await session.flush()
                    session.add(JobAssignment(job_id=job.id, user_id=manager.id))
                    print(f"created job  {job.id}  {job.title}")
        await session.commit()
    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", default="Demo Org")
    parser.add_argument("--admin-email", default="admin@example.com")
    parser.add_argument("--password", required=True, help="password for every seeded user (min 10 chars)")
    parser.add_argument("--no-demo", action="store_true", help="only create the org and admin")
    args = parser.parse_args()
    if len(args.password) < 10:
        parser.error("password must be at least 10 characters")
    asyncio.run(seed(args.org, args.admin_email, args.password, with_demo=not args.no_demo))


if __name__ == "__main__":
    main()
