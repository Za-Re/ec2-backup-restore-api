import boto3
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException

app = FastAPI(title="EC2 Backup & Restore API")

# Region and credentials come from ~/.aws (same as the CLI)
ec2 = boto3.client("ec2")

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

def snapshot_to_dict(s):
    tags = {t["Key"]: t["Value"] for t in s.get("Tags", [])}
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

@app.get("/instances/{instance_id}/backups")
def list_backups(instance_id: str):
    resp = ec2.describe_snapshots(
        OwnerIds=["self"],
        Filters=[
            {"Name": "tag:Project", "Values": [PROJECT]},
            {"Name": "tag:InstanceId", "Values": [instance_id]},
        ],
    )
    snaps = sorted(resp["Snapshots"], key=lambda s: s["StartTime"], reverse=True)
    return [snapshot_to_dict(s) for s in snaps]

@app.get("/backups/{snapshot_id}")
def get_backup(snapshot_id: str):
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
    if snapshot_to_dict(snap)["instance_id"] is None or not any(
        t["Key"] == "Project" and t["Value"] == PROJECT for t in snap.get("Tags", [])
    ):
        raise HTTPException(404, f"Backup not found: {snapshot_id}")
    return snapshot_to_dict(snap)