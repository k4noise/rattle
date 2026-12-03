"""Формирование демонстрационного задания из живого /openapi.json.

python -m rattle.demo_job --base-url http://127.0.0.1:8001 > demo-job.json
Ничего не отправляет в Rattle: JSON задания выводится в stdout.
"""

import argparse
from collections.abc import Sequence

import httpx

from rattle.job_models import JobCreate, JobOptions
from rattle.openapi import OpenAPIParser


def build_demo_job(base_url: str, client: httpx.Client) -> JobCreate:
    """Загружает и проверяет схему без переписывания; клиент принадлежит вызывающему."""
    base_url = base_url.rstrip("/")
    response = client.get(base_url + "/openapi.json")
    response.raise_for_status()
    spec = response.text
    OpenAPIParser().parse(spec)
    return JobCreate(
        spec=spec,
        base_url=base_url,
        availability_url=base_url + "/health",
        options=JobOptions(max_cases=100, max_crashes=3, max_minimization_checks=50, timeout=2),
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    args = parser.parse_args(argv)
    with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
        job = build_demo_job(args.base_url, client)
    print(job.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
