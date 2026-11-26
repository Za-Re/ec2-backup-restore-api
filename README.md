# EC2 Backup & Restore API

A REST API to back up an EC2 instance's root EBS volume before a risky upgrade,
and to restore from a snapshot if the upgrade fails.

Scenario: a legacy app on EC2 needs an upgrade. Development and testing
use a cheap Linux instance (`t4g.nano`, Amazon Linux 2023).

## Structure

```
app/main.py        FastAPI app (runs locally, talks to AWS via boto3)
terraform/
  terraform.tf     Terraform version + required providers
  providers.tf     AWS provider config (region, default tags)
  main.tf          AMI lookup + target instance
  iam.tf           Instance role + profile for SSM
  network.tf       Security group
  outputs.tf       Values the API needs
requirements.txt
```

The API runs on the developer machine. Terraform only creates the instance that gets
backed up and restored.

## API

| Method | Path | Purpose |
|--------|------|---------|
| GET    | `/instances/{id}` | State, AZ, root device name, attached volumes |
| POST   | `/instances/{id}/backups` | `{stop_first, description}` → 202 `{job_id}` |
| GET    | `/instances/{id}/backups` | List snapshots (id, StartTime, state, progress, size) |
| GET    | `/backups/{snapshot_id}` | One backup |
| DELETE | `/backups/{snapshot_id}` | Delete a snapshot |
| POST   | `/instances/{id}/restore` | `{snapshot_id}` → 202 `{job_id}` |
| GET    | `/jobs/{job_id}` | pending / running / succeeded / failed + step + error |

## How to run

### One-time account setup (per region)

```bash
# Block public sharing of all EBS snapshots in the current region (eu-central-1)
aws ec2 enable-snapshot-block-public-access --state block-all-sharing
```

Check it: `aws ec2 get-snapshot-block-public-access-state`

### Dev setup

Requires `terraform` and [`tflint`](https://github.com/terraform-linters/tflint) on PATH.

```bash
pip install pre-commit
pre-commit install                      # fmt, validate, tflint run on every commit
(cd terraform && terraform init && tflint --init)
```

## Cost & teardown

After every session do:

1. `terraform destroy` in `terraform/`
2. Delete snapshots created by the API. They are **not** in Terraform state:
   `aws ec2 describe-snapshots --owner-ids self --filters Name=tag:Project,Values=ec2-backup-restore`
3. Delete old root volumes left behind by restores:
   `aws ec2 describe-volumes --filters Name=status,Values=available`

Set budget alert e.g. at $10.

## Security

### In place (free)

- MFA on the root user and the admin user; root user is not used
- No SSH: the security group has no inbound rules, and shell access goes through SSM Session Manager
- IMDSv2 required on the instance
- Root EBS volume encrypted (AWS-managed key)
- EBS snapshot Block Public Access enabled at the account level
- API binds to `127.0.0.1` only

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
