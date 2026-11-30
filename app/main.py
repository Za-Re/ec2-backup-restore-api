import boto3
import uuid
from datetime import datetime, timezone
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field

app = FastAPI(title="EC2 Backup & Restore API")

# Region and credentials come from ~/.aws (same as the CLI)
ec2 = boto3.client("ec2")

# ponytail: in-memory, lost on restart; DynamoDB + a queue if jobs must survive restarts
jobs = {}

def start_job(background_tasks, kind, instance_id, fn, *args):
    # ponytail: check-then-insert isn't atomic; two requests in the same instant could both pass
    if any(j["instance_id"] == instance_id and j["status"] in ("pending", "running")
            for j in jobs.values()):
        raise HTTPException(409, f"Another job is already running for {instance_id}")

    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "type": kind,
        "instance_id": instance_id,
        "status": "pending",
        "step": None,
        "error": None,
        "result": None,
        "created_at": datetime.now(timezone.utc),
    }
    jobs[job_id] = job
    background_tasks.add_task(run_job, job, fn, *args)
    return {"job_id": job_id}

def run_job(job, fn, *args):
    job["status"] = "running"
    try:
        fn(job, *args)
        job["status"] = "succeeded"
        job["step"] = "done"
    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)

@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    """Status of a backup or restore job: pending, running, succeeded or failed."""
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, f"Job not found: {job_id}")
    return job

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/instances/{instance_id}")
def get_instance(instance_id: str):
    try:
        resp = ec2.describe_instances(InstanceIds=[instance_id])
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "InvalidInstanceID.Malformed":
            raise HTTPException(400, f"Malformed instance id: {instance_id}")
        if code == "InvalidInstanceID.NotFound":
            raise HTTPException(404, f"Instance not found: {instance_id}")
        raise

    inst = resp["Reservations"][0]["Instances"][0]
    return {
        "instance_id": inst["InstanceId"],
        "state": inst["State"]["Name"],
        "availability_zone": inst["Placement"]["AvailabilityZone"],
        "root_device_name": inst.get("RootDeviceName"),
        "volumes": [
            {"device_name": m["DeviceName"], "volume_id": m["Ebs"]["VolumeId"]}
            for m in inst.get("BlockDeviceMappings", [])
        ],
    }

PROJECT = "ec2-backup-restore"

def all_tags(resource):
    return {t["Key"]: t["Value"] for t in resource.get("Tags", [])}

def snapshot_to_dict(s):
    tags = all_tags(s)
    return {
        "snapshot_id": s["SnapshotId"],
        "instance_id": tags.get("InstanceId"),
        "volume_id": s["VolumeId"],
        "description": s.get("Description"),
        "start_time": s["StartTime"],
        "state": s["State"],
        "progress": s.get("Progress"),
        "size_gib": s["VolumeSize"],
    }

def query_backups(instance_id=None):
    filters = [{"Name": "tag:Project", "Values": [PROJECT]}]
    if instance_id:
        filters.append({"Name": "tag:InstanceId", "Values": [instance_id]})
    # ponytail: single call, no pagination; fine for a few hundred snapshots
    resp = ec2.describe_snapshots(OwnerIds=["self"], Filters=filters)
    snaps = sorted(resp["Snapshots"], key=lambda s: s["StartTime"], reverse=True)
    return [snapshot_to_dict(s) for s in snaps]


@app.get("/backups")
def list_all_backups():
    """List all backups made by this API, across all instances, newest first.

    Includes backups of instances that no longer exist; `instance_id` shows where each came from.
    """
    return query_backups()


@app.get("/instances/{instance_id}/backups")
def list_backups(instance_id: str):
    """List backups of one instance, newest first.

    Only snapshots created by this API are returned. Works for deleted instances too,
    since backups outlive their instance.
    """
    return query_backups(instance_id)

@app.get("/backups/{snapshot_id}")
def get_backup(snapshot_id: str):
    """Get one backup.

    Returns 404 for snapshots not created by this API, even if they exist in the account.
    """
    try:
        resp = ec2.describe_snapshots(SnapshotIds=[snapshot_id], OwnerIds=["self"])
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "InvalidParameterValue":
            raise HTTPException(400, f"Malformed snapshot id: {snapshot_id}")
        if code == "InvalidSnapshot.NotFound":
            raise HTTPException(404, f"Backup not found: {snapshot_id}")
        raise

    snap = resp["Snapshots"][0]
    tags = all_tags(snap)
    if tags.get("Project") != PROJECT or not tags.get("InstanceId"):
        raise HTTPException(404, f"Backup not found: {snapshot_id}")
    return snapshot_to_dict(snap)

class BackupRequest(BaseModel):
    stop_first: bool = False
    description: str = Field("", max_length=255)

# ponytail: root volume only; data volumes are neither backed up nor restored. Use create_snapshots (multi-volume) if they matter
def find_root_volume(inst):
    root = next(
        (v for v in inst["volumes"] if v["device_name"] == inst["root_device_name"]),
        None,
    )
    if root is None:
        raise HTTPException(409, f"Instance has no root volume attached: {inst['instance_id']}")
    return root

def do_backup(job, instance_id, volume_id, description, stop_first):
    if stop_first:
        job["step"] = "stopping instance"
        ec2.stop_instances(InstanceIds=[instance_id])
        ec2.get_waiter("instance_stopped").wait(InstanceIds=[instance_id])

    try:
        job["step"] = "creating_snapshot"
        snap = ec2.create_snapshot(
            VolumeId=volume_id,
            Description=description,
            TagSpecifications=[{
                "ResourceType": "snapshot",
                "Tags": [
                    {"Key": "Project", "Value": PROJECT},
                    {"Key": "InstanceId", "Value": instance_id},
                ]
            }],
        )
        job["result"] = {"snapshot_id": snap["SnapshotId"]}
    finally:
        if stop_first:
            ec2.start_instances(InstanceIds=[instance_id])

    job["step"] = "waiting for snapshot to complete"
    ec2.get_waiter("snapshot_completed").wait(
        SnapshotIds=[snap["SnapshotId"]],
        WaiterConfig={"Delay":15, "MaxAttempts": 240} # up to 1 hour- first snapshot might take long
    )

@app.post("/instances/{instance_id}/backups", status_code=202)
def create_backup(instance_id: str, req: BackupRequest, background_tasks: BackgroundTasks):
    """Start a backup of the instance's root volume. Returns a job id to poll.

    The job succeeds once the snapshot is `completed` and safe to restore from.
    With `stop_first`, a running instance is stopped for a consistent snapshot
    and started again as soon as the snapshot is initiated.
    """
    inst = get_instance(instance_id)
    root_volume = find_root_volume(inst)

    return start_job(
        background_tasks, "backup", instance_id, do_backup,
        instance_id,
        root_volume["volume_id"],
        req.description or f"Backup of {instance_id}",
        req.stop_first and inst["state"] == "running",
    )

class RestoreRequest(BaseModel):
    snapshot_id: str

# ponytail: on failure the instance is left stopped and a new volume may be orphaned (id in job result); clean up by hand
def do_restore(job, instance_id, az, device, old_volume_id, snapshot_id, was_running):
    if was_running:
        job["step"] = "stopping instance"
        ec2.stop_instances(InstanceIds=[instance_id])
        ec2.get_waiter("instance_stopped").wait(InstanceIds=[instance_id])

    job["step"] = "creating volume from snapshot"
    new_volume_id = ec2.create_volume(
        SnapshotId=snapshot_id,
        AvailabilityZone=az,
        VolumeType="gp3",  # ponytail: hardcoded; copy the old volume's type if it isn't gp3
        TagSpecifications=[{
            "ResourceType": "volume",
            "Tags": [
                {"Key": "Project", "Value": PROJECT},
                {"Key": "InstanceId", "Value": instance_id},
                {"Key": "RestoredFrom", "Value": snapshot_id},
            ],
        }],
    )["VolumeId"]
    job["result"] = {"new_volume_id": new_volume_id, "old_volume_id": old_volume_id}
    ec2.get_waiter("volume_available").wait(VolumeIds=[new_volume_id])

    job["step"] = "detaching old root volume"
    ec2.detach_volume(VolumeId=old_volume_id, InstanceId=instance_id)
    ec2.get_waiter("volume_available").wait(VolumeIds=[old_volume_id])

    try:
        job["step"] = "attaching new root volume"
        ec2.attach_volume(VolumeId=new_volume_id, InstanceId=instance_id, Device=device)
        ec2.get_waiter("volume_in_use").wait(VolumeIds=[new_volume_id])
    except Exception:
        # Never leave the instance without a root volume
        ec2.attach_volume(VolumeId=old_volume_id, InstanceId=instance_id, Device=device)
        raise

    # AttachVolume sets DeleteOnTermination=false; restore the launch default
    ec2.modify_instance_attribute(
        InstanceId=instance_id,
        BlockDeviceMappings=[{"DeviceName": device, "Ebs": {"DeleteOnTermination": True}}],
    )

    if was_running:
        job["step"] = "starting instance"
        ec2.start_instances(InstanceIds=[instance_id])
        ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id])


@app.post("/instances/{instance_id}/restore", status_code=202)
def restore(instance_id: str, req: RestoreRequest, background_tasks: BackgroundTasks):
    """Replace the instance's root volume with a new one built from a backup.

    The instance is stopped during the restore and started again if it was running.
    The old root volume is kept (detached) so the restore can be undone; its id is in
    the job result. Delete it manually once you're happy with the restore.
    """
    inst = get_instance(instance_id)
    backup = get_backup(req.snapshot_id)

    if backup["instance_id"] != instance_id:
        raise HTTPException(400, f"Backup {req.snapshot_id} belongs to {backup['instance_id']}")
    if backup["state"] != "completed":
        raise HTTPException(409, f"Backup is not completed yet: {backup['state']}")
    if inst["state"] not in ("running", "stopped"):
        raise HTTPException(409, f"Instance must be running or stopped, is {inst['state']}")
    root_volume = find_root_volume(inst)

    return start_job(
        background_tasks, "restore", instance_id, do_restore,
        instance_id,
        inst["availability_zone"],
        inst["root_device_name"],
        root_volume["volume_id"],
        req.snapshot_id,
        inst["state"] == "running",
    )

@app.delete("/backups/{snapshot_id}", status_code=204)
def delete_backup(snapshot_id: str):
    """Delete a backup.

    Only snapshots created by this API can be deleted; others return 404.
    """
    backup = get_backup(snapshot_id)
    if backup["state"] == "pending":
        raise HTTPException(409, f"Backup is still being created: {snapshot_id}")

    try:
        ec2.delete_snapshot(SnapshotId=snapshot_id)
    except ClientError as e:
        if e.response["Error"]["Code"] == "InvalidSnapshot.InUse":
            raise HTTPException(409, f"Backup is in use, e.g. by an AMI: {snapshot_id}")
        raise

 