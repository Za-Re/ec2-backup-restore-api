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