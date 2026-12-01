"""Allow ``python -m app`` to start the desktop application."""

from app.main import main

raise SystemExit(main())
