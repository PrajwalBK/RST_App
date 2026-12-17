"""Capture a few real camera snapshots without starting simulated machine services."""
import argparse
from datetime import datetime, timezone
from getpass import getpass
import hashlib
from pathlib import Path
import shutil
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backend.services.camera import capture_rtsp, task_directory, write_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--camera', required=True, help='Camera label, e.g. front')
    parser.add_argument('--count', type=int, default=3, choices=range(1, 21))
    parser.add_argument('--data', type=Path, default=Path('data'))
    parser.add_argument('--ffmpeg', default='ffmpeg')
    args = parser.parse_args()
    url = getpass('Camera RTSP URL (hidden; include credentials if needed): ')
    args.data.mkdir(parents=True, exist_ok=True)
    for _ in range(args.count):
        if shutil.disk_usage(args.data).free < 1_073_741_824:
            parser.exit(1, 'Capture stopped: less than 1 GiB free.\n')
        task_id = str(uuid4())
        directory = task_directory(args.data, task_id)
        task_directory(args.data, task_id, 'processed').parent.mkdir(parents=True, exist_ok=True)
        metadata = {'task_id': task_id, 'camera_id': args.camera,
                    'requested_at': datetime.now(timezone.utc).isoformat(),
                    'task_type': 'camera_test', 'simulated': False, 'status': 'CAPTURING'}
        write_metadata(directory, metadata)
        try:
            capture_rtsp(directory / 'snapshot.png', url, args.ffmpeg)
        except Exception as error:
            write_metadata(directory, dict(metadata, status='CAPTURE_FAILED', error=type(error).__name__))
            parser.exit(1, f'Capture failed ({type(error).__name__}). Check FFmpeg, network and RTSP settings.\n')
        write_metadata(directory, dict(metadata, status='WAITING_FOR_OCR',
            checksum=hashlib.sha256((directory / 'snapshot.png').read_bytes()).hexdigest()))
        print(f'Snapshot saved: {(directory / "snapshot.png").resolve()}')
    print('Real snapshots are pending OCR. No inference was run.')


if __name__ == '__main__':
    main()
