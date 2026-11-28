"""Trusted local lab CLI. Input is strict JSON via stdin; output is JSON."""
import argparse
import fcntl
import json
import sys
from app.capabilities.lab_plan import LabPlan, LabRequest
from app.infrastructure.ryu.lab_adapter import LabRyu
from app.policy.lab.service import LabService


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'compile', 'apply', 'status', 'remove'))
    parser.add_argument('--confirm-isolated-lab', action='store_true')
    parser.add_argument('--confirm-orphan', action='store_true')
    args = parser.parse_args()
    if args.command in ('apply', 'remove') and not args.confirm_isolated_lab:
        parser.error('network mutations require --confirm-isolated-lab')
    if args.confirm_orphan and args.command != 'remove':
        parser.error('--confirm-orphan only valid for remove')
    adapter = None
    lock = None
    try:
        raw = json.load(sys.stdin)
        if args.command == 'compile':
            plan = LabPlan.model_validate(raw)
            resource, flows = plan.compile()
            result = {'kind': plan.kind, 'resource': resource, 'flows': flows}
        else:
            lock = open("/tmp/llnet-stage6.lock", "a")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            adapter = LabRyu()
            service = LabService(adapter)
            if args.command == 'plan':
                result = service.plan(LabRequest.model_validate(raw)).model_dump(mode='json')
            else:
                plan = LabPlan.model_validate(raw)
                result = (service.remove(plan, allow_orphan=args.confirm_orphan) if args.command == 'remove'
                          else getattr(service, args.command)(plan))
        print(json.dumps(result, indent=2))
    except Exception as exc:
        print(f'FAIL: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    finally:
        if adapter is not None:
            adapter.close()
        if lock is not None:
            lock.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
