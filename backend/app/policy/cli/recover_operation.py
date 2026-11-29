"""Readback-only recovery of a quarantined Diamond operation."""
import argparse
from app.policy.reconciliation.recovery import recover


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation_id')
    parser.add_argument('--confirm-worker-stopped', action='store_true', required=True)
    args = parser.parse_args()
    print(recover(args.operation_id, confirm_worker_stopped=args.confirm_worker_stopped))


if __name__ == '__main__':
    main()
