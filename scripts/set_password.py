"""Set (or reset) a user's password from the command line. Asks twice so typos are caught;
the password is never echoed or stored in shell history.

    python -m scripts.set_password --email you@example.com
"""

import argparse
import asyncio
import getpass

from sqlalchemy import select

from auth.security import hash_password
from core.config import get_settings
from db.models import User
from db.session import make_engine, make_sessionmaker


async def set_password(email: str, password: str) -> bool:
    engine = make_engine(get_settings())
    try:
        async with make_sessionmaker(engine)() as session:
            user = await session.scalar(select(User).where(User.email == email.lower()))
            if user is None:
                return False
            user.password_hash = hash_password(password)
            await session.commit()
            return True
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    first = getpass.getpass("New password (min 10 characters): ")
    if len(first) < 10:
        raise SystemExit("Password must be at least 10 characters. Nothing changed.")
    if getpass.getpass("Type it again: ") != first:
        raise SystemExit("The two passwords didn't match. Nothing changed.")
    if not asyncio.run(set_password(args.email, first)):
        raise SystemExit(f"No user with email {args.email}. Create one with scripts.seed first.")
    print(f"Password updated for {args.email.lower()}. Sign in with the new password.")


if __name__ == "__main__":
    main()
