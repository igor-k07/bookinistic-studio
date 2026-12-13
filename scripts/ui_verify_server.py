"""Compatibility entry point for the browser verification runbook."""

if __package__:
    from .test_server import main
else:
    from test_server import main


if __name__ == "__main__":
    raise SystemExit(main(output_prefix="UI_VERIFY"))
