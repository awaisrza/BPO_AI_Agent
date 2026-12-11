"""Record campaign script lines into the v2 audio library (run on the GPU host).

  python run_voice_library_builder.py                     # keep processing the queue
  python run_voice_library_builder.py --once              # process queued jobs, then exit
  python run_voice_library_builder.py --campaign <uuid>   # queue + build one campaign now
"""

import argparse

from app.voice_library_builder import run_builder

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="process the queue once and exit")
    parser.add_argument("--campaign", help="campaign UUID to build right now")
    args = parser.parse_args()
    run_builder(once=args.once, campaign_id=args.campaign)
