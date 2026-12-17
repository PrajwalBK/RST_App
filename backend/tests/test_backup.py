import sqlite3
import pytest
from scripts.local_backup import backup, restore, verify


def test_backup_restore_and_corruption_detection(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    with sqlite3.connect(data / 'development.db') as connection:
        connection.execute('CREATE TABLE evidence (id TEXT PRIMARY KEY)')
        connection.execute("INSERT INTO evidence VALUES ('retained')")
    (data / 'ocr_images').mkdir()
    (data / 'ocr_images' / 'original.png').write_bytes(b'original bytes')
    snapshot = backup(data, tmp_path / 'backup')
    restored = restore(snapshot, tmp_path / 'restored')
    with sqlite3.connect(restored / 'development.db') as connection:
        assert connection.execute('SELECT id FROM evidence').fetchone()[0] == 'retained'
    assert (restored / 'ocr_images' / 'original.png').read_bytes() == b'original bytes'
    with pytest.raises(FileExistsError):
        restore(snapshot, restored)
    (snapshot / 'ocr_images' / 'original.png').write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='integrity'):
        verify(snapshot)
