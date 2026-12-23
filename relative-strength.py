import os
import sys
from pathlib import Path

from rs_publication import latest_completed_session, should_generate, validate_and_manifest


def main():
    output = Path(__file__).resolve().parent / "output"
    output.mkdir(exist_ok=True)
    # No old generated marker (or stale anchor) may survive a failed/skip run.
    for name in ("rs_meta.json", "RSRATING.csv"):
        (output / name).unlink(missing_ok=True)
    previous = Path(os.environ["RS_PREVIOUS_OUTPUT"]) if "RS_PREVIOUS_OUTPUT" in os.environ else None
    session = latest_completed_session()
    if not should_generate(previous, session):
        print(f"RS already published for {session}; no new market session.")
        return

    # Delay imports: rs_data fetches the universe during import.
    import rs_data
    import rs_ranking

    skip_enter = len(sys.argv) > 1 and sys.argv[1] == "true"
    force_tda = len(sys.argv) > 2 and sys.argv[2] == "true"
    api_key = sys.argv[3] if len(sys.argv) > 3 else rs_data.API_KEY
    rs_data.main(force_tda, api_key, market_session=session)
    rs_ranking.main(skip_enter, market_session=session)
    meta = validate_and_manifest(output, session, previous)
    print(f"Validated RS publication: {meta}")


if __name__ == "__main__":
    main()
