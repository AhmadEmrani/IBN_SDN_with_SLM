"""Stage one confirmed resource finding for the shared Airflow runner."""
import argparse
import json
from app.policy.reconciliation.resource_observer import stage_resource_repair


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('finding_id')
    args = parser.parse_args()
    result = stage_resource_repair(finding_id=args.finding_id)
    if result is None:
        parser.exit(1, 'Finding not eligible for repair\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
