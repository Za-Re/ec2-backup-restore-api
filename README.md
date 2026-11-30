# EC2 Backup & Restore API

A REST API to back up an EC2 instance's root EBS volume before a risky upgrade,
and to restore from a snapshot if the upgrade fails.

Scenario: a legacy app on EC2 needs an upgrade. Development and testing
use a cheap Linux instance (`t4g.nano`, Amazon Linux 2023).

## Architecture

- `app/`: FastAPI app. Runs on the developer machine and talks to AWS via boto3.
- `terraform/`: creates only the target instance (plus its IAM role and security group).
  Backups and restored volumes are created by the API, not Terraform.

## API

Interactive docs: http://127.0.0.1:8000/docs

| Method | Path | Purpose |
|--------|------|---------|
| GET    | `/health` | Liveness check |
| GET    | `/instances/{id}` | State, AZ, root device name, attached volumes |
| POST   | `/instances/{id}/backups` | `{stop_first, description}` → 202 `{job_id}` |
| GET    | `/instances/{id}/backups` | Backups of one instance, newest first (works for deleted instances) |
| GET    | `/backups` | All backups across instances, newest first |
| GET    | `/backups/{snapshot_id}` | One backup |
| DELETE | `/backups/{snapshot_id}` | Delete a backup → 204 |
| POST   | `/instances/{id}/restore` | `{snapshot_id}` → 202 `{job_id}` |
| GET    | `/jobs/{job_id}` | pending / running / succeeded / failed + step + error + result |

How it works:

- **Backups** are snapshots tagged `Project=ec2-backup-restore` and `InstanceId=<id>`.
  The API only lists, returns and deletes snapshots with these tags.
- **Backup job** succeeds once the snapshot is `completed`. With `stop_first`, the instance
  is stopped before the snapshot and started again right after it is initiated.
- **Restore job**: stop → create volume from snapshot (same AZ, tagged `RestoredFrom`) →
  detach old root → attach new root → start (if it was running). If attaching fails,
  the old root is reattached. The backup must be `completed` and belong to the same instance.
- **The old root volume is kept** after a restore, so it can be undone. Its id is in the
  job result; delete it by hand once the restore is verified.
- Only one job per instance at a time (409 otherwise).

## How to run

### One-time account setup (per region)

```bash
# Block public sharing of all EBS snapshots in the current region (eu-central-1)
aws ec2 enable-snapshot-block-public-access --state block-all-sharing
```

Check it: `aws ec2 get-snapshot-block-public-access-state`

### Dev setup

Requires `terraform`, [`tflint`](https://github.com/terraform-linters/tflint) and the
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) on PATH.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pre-commit install
(cd terraform && terraform init && tflint --init)
```

### Run

```bash
(cd terraform && terraform apply)        # target instance; id in the output
uvicorn app.main:app --reload            # API on 127.0.0.1:8000
aws ssm start-session --target <id>      # shell on the instance (no SSH)
```

AWS credentials and region come from `~/.aws` (boto3 reads `AWS_DEFAULT_REGION`, not `AWS_REGION`).

Don't save code changes while a job is running: `--reload` restarts the server, the job is
lost, and the instance may be left stopped.

## Cost & teardown

After every session:

1. Delete backups: `GET /backups`, then `DELETE /backups/{snapshot_id}`.
   Snapshots are **not** in Terraform state.
2. Delete old root volumes left behind by restores:
   `aws ec2 describe-volumes --filters Name=status,Values=available`, then
   `aws ec2 delete-volume --volume-id <id>`
3. `terraform destroy` in `terraform/`

Budget alert set at $10.

**Read `terraform plan` before `apply`.** The AMI lookup uses `most_recent = true`, so once
AWS publishes a newer AMI, the plan replaces the instance, which would wipe a restored server.

## Limitations

Deliberate shortcuts, marked `ponytail:` in the code:

- Jobs are in memory: lost on restart
- Only the root volume is backed up and restored
- Restored volumes are always `gp3`
- A failed restore leaves the instance stopped and may leave an orphaned volume
- No pagination when listing backups

## Security

### In place (free)

- MFA on the root user and the admin user; root user is not used
- No SSH: the security group has no inbound rules, and shell access goes through SSM Session Manager
- IMDSv2 required on the instance
- Root EBS volume encrypted (AWS-managed key); restored volumes inherit encryption
- EBS snapshot Block Public Access enabled at the account level
- API binds to `127.0.0.1` only
- API can only delete or restore snapshots it created (tag check)

### Known gaps (to fix for production)

| Gap | Risk | Production fix | Extra cost |
|-----|------|----------------|------------|
| CLI uses an IAM user with long-lived access keys | Leaked keys give full account access; MFA does not protect API keys | IAM Identity Center (SSO) for people; workload roles (instance profile, ECS task role, OIDC for CI) for apps | Free |
| App runs with admin permissions | A bug or misuse can affect any resource | Least-privilege role assumed via STS, scoped with tag conditions (`ec2:ResourceTag/Project`) | Free |
| API has no auth and uses plain HTTP | Anyone who can reach it can stop or restore servers | API Gateway / ALB with TLS and IAM or OIDC auth, private network | Yes |
| Job state is in memory | Lost on restart; no audit of who triggered what | Persistent store (DynamoDB) + request logging | Yes |
| Terraform state is local | Contains resource details; no locking; can be lost | S3 backend with encryption, versioning and lockfile | Cents |
| Instance has a public IP (needed for SSM without endpoints) | Reachable surface if SG is ever opened | Private subnet + SSM VPC interface endpoints | ~$0.03/h |
| Default VPC | Shared, permissive defaults | Dedicated VPC with private subnets | NAT/endpoints |
| EBS encryption uses the AWS-managed key | No custom key policy; snapshots can't be shared cross-account | Customer-managed KMS key | $1/month |
| SSM sessions are not logged to S3/CloudWatch | No record of commands run in sessions | Session Manager logging | Storage |
| Snapshots are crash-consistent unless `stop_first` | Possible data inconsistency on Windows | VSS-enabled snapshots (`AWSEC2-CreateVssSnapshot`) | Free |
