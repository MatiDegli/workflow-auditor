import sys


def main() -> int:
    if sys.argv[1:2] == ["note-quota"]:  # Runs at every refresh of a status line: without loading the reports.
        from .quota_notes import main as note_quota
        return note_quota(sys.argv[2:])
    from .cli import main as others
    return others()


if __name__ == "__main__":
    raise SystemExit(main())
