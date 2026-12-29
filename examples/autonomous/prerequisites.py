"""Resume a dependent observatory check using only synthetic local observations."""

import asyncio
import json
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_autonomous.adapters.local import Observatory, load_profile, make_plan, read_brief
from qa_autonomous.adapters.sqlite import SQLiteStore
from qa_autonomous.core.engine import Runner, new_run
from qa_autonomous.core.plan import Plan
from qa_autonomous.sdk.messages import digest, utc_now


async def run(path: Path) -> None:
    data = make_plan(read_brief("demo"), "pass").model_dump(mode="json")
    clear, service = data["checks"]
    service["prerequisites"] = [clear["check_id"]]
    data["checks"] = [service, clear]  # Declare the dependent first.
    plan = Plan.model_validate_json(json.dumps(data))
    profile = load_profile("demo")
    request = new_run(
        plan=plan,
        owner="local",
        request_id="preview",
        profile="demo",
        provider=profile.providers["model"],
        provider_hash=digest(profile),
        now=utc_now(),
    )
    async with aclosing(SQLiteStore(path)) as store:
        runner = Runner(store, Observatory(plan), profile.model(), digest(profile))
        paused = await runner.drive(await store.create(request), steps=1)
        assert list(paused.records) == ["clear"]

    async with aclosing(SQLiteStore(path)) as store:
        saved = await store.load(paused.run_id, "local")
        runner = Runner(store, Observatory(saved.plan), profile.model(), digest(profile))
        done = await runner.drive(saved)
        report = (await store.report(done.run_id, "local"))["report"]
        assert report["plan_ref"] == plan.ref
        assert done.records["service"].refs == (paused.records["clear"].ref,)
        print(
            json.dumps(
                {
                    "before_resume": list(paused.records),
                    "after_resume": list(done.records),
                    "reads": report["usage"]["reads"],
                    "verdict": report["verdict"],
                    "plan_ref": report["plan_ref"],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory) / "observatory.db"))
