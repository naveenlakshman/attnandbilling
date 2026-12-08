"""Apply the reviewed improvement changes while retaining live exam features."""
import hashlib
import json
from pathlib import Path


def apply(root, manifest_path):
    root=Path(root)
    manifest=json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    outputs={}
    for name,record in manifest.items():
        path=root/name
        source=path.read_text(encoding='utf-8')
        assert hashlib.sha256(source.encode()).hexdigest()==record['before_sha256'], 'Unexpected exam baseline: '+name
        lines=source.splitlines(True)
        for edit in reversed(record['edits']):
            lines[edit['start']:edit['end']]=edit['lines']
        result=''.join(lines)
        assert hashlib.sha256(result.encode()).hexdigest()==record['after_sha256'], 'Unexpected exam overlay result: '+name
        outputs[path]=result
    for path,result in outputs.items():
        path.write_text(result,encoding='utf-8')


if __name__=='__main__':
    apply('/app','/tmp/exam-improvement-overlay.json')
