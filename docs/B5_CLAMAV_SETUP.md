# B5: run the virus scanner (ClamAV) on AWS

Work pack task B5 (card OR-006). The application side is already built and tested: `common/scanning.py` sends every upload to a ClamAV daemon when `CLAMAV_HOST` is set, and until then every upload shows "Not scanned yet". What is missing is the daemon itself. This guide is the exact set of steps for whoever holds AWS access (O9). Nothing in this repository starts it.

Do staging first, because the penetration test uses staging. Then production.

## 0. Before you start

- **Approval.** This adds a service that runs all the time: one Fargate task of 1 vCPU and 4 GB (ClamAV loads its virus signatures into memory, so it cannot be made much smaller). At list prices for us-east-1 that is roughly US$40 a month per environment, plus a few cents for the private DNS zone. Prices change: check the AWS pricing page. The work pack rule is that nothing commits spending, so get the Founder's approval and add it to the decision register first.
- **Access.** Admin AWS login (O9: either Gbemileke gets a limited user for this, or the owner runs it). Set the shell variables from `docs/aws-deployment.md` step 0, with `ENV=staging`, and have `VPC_ID`, `PUBLIC_SUBNETS`, `TASKS_SG` and `ACCOUNT` set (step 4 explains how to read them back).
- **Execution role.** `EXECUTION_ROLE_ARN` is the existing task execution role from step 10a (`beldium-$ENV-ecs-execution`). The scanner needs only its log permissions, no secrets.

## 1. Security group: only the web tasks may reach the scanner

```bash
CLAMAV_SG=$(aws ec2 create-security-group --vpc-id "$VPC_ID" \
  --group-name beldium-$ENV-clamav --description "Beldium $ENV ClamAV" --query GroupId --output text)
aws ec2 authorize-security-group-ingress --group-id "$CLAMAV_SG" --protocol tcp --port 3310 --source-group "$TASKS_SG"
echo "$CLAMAV_SG"
```

`beldium-$ENV-tasks` is the group the web, worker and beat tasks use. The scanner group gets that one inbound rule and nothing else. Leave outbound open: ClamAV downloads signature updates from the internet, which is why the task runs in the public subnets with a public address like the other services (there is no NAT gateway).

## 2. A stable private name

A task's IP address changes on every restart, so the web tasks must reach the scanner by name. Create a private DNS name with AWS Cloud Map:

```bash
OP=$(aws servicediscovery create-private-dns-namespace --name beldium-$ENV.internal --vpc "$VPC_ID" \
  --query OperationId --output text)
# Wait until this prints SUCCESS, then read the namespace id:
aws servicediscovery get-operation --operation-id "$OP" --query 'Operation.[Status,Targets.NAMESPACE]' --output text
NS_ID=<the namespace id printed above>

SD_ID=$(aws servicediscovery create-service --name clamav --namespace-id "$NS_ID" \
  --dns-config 'RoutingPolicy=MULTIVALUE,DnsRecords=[{Type=A,TTL=10}]' \
  --health-check-custom-config FailureThreshold=1 --query Service.Id --output text)
SD_ARN=$(aws servicediscovery get-service --id "$SD_ID" --query Service.Arn --output text)
```

The scanner's name will be `clamav.beldium-$ENV.internal` (for example `clamav.beldium-staging.internal`).

## 3. Task definition and service

`deploy/clamav/task-definition.template.json` holds the task definition. Fill in the placeholders, register it, and start one task:

```bash
sed -e "s|__ENV__|$ENV|g" -e "s|__EXECUTION_ROLE_ARN__|$EXECUTION_ROLE_ARN|g" \
  deploy/clamav/task-definition.template.json > /tmp/clamav-$ENV.json
aws ecs register-task-definition --cli-input-json file:///tmp/clamav-$ENV.json --query 'taskDefinition.taskDefinitionArn'

aws ecs create-service --cluster beldium-$ENV --service-name beldium-$ENV-clamav \
  --task-definition beldium-$ENV-clamav --desired-count 1 --launch-type FARGATE \
  --service-registries registryArn="$SD_ARN" \
  --network-configuration "awsvpcConfiguration={subnets=[$PUBLIC_SUBNETS],securityGroups=[$CLAMAV_SG],assignPublicIp=ENABLED}"
```

Start-up takes about 5 minutes while the signatures load. Wait, then check the log:

```bash
aws ecs wait services-stable --cluster beldium-$ENV --services beldium-$ENV-clamav
aws logs tail /ecs/beldium-$ENV --since 15m --filter-pattern clamav | tail -20
```

You are looking for a line saying clamd is listening (`socket found, clamd started`). Keep desired count at 1.

## 4. Point the app at it (a pull request in the backend)

In `deploy/ecs/config.json`, under `web` and its `environment`, add:

```json
"CLAMAV_HOST": "clamav.beldium-staging.internal"
```

(use `clamav.beldium-production.internal` for production). Only `web` needs it: uploads are read and scanned inside the web request (`compliance/direct_uploads.py`, `vault/services.py`). Because staging and production both render from this one file, merge the change into the `staging` branch first, wait for the deploy, test, then do the same for `main` once the production scanner exists. Create the production scanner (steps 1 to 3 with `ENV=production`) before the change reaches `main`, or production uploads will go back to "Not scanned yet" without a scanner (the app treats an unreachable scanner as "not scanned", never as clean).

## 5. Prove it (the evidence for OR-006)

1. Run the built-in check inside a running web task (ECS Exec, see the Reference section of `docs/aws-deployment.md`):

   ```bash
   python manage.py check_scanner
   ```

   Expected: `Harmless file: clean`, `EICAR test file: infected`, `Scanner works`. EICAR is the industry's harmless test string; it cannot damage anything.
2. Upload one ordinary PDF through the application (for example a document on an application in staging). Screenshot its status changing from "Not scanned yet" to scanned.
3. Keep both screenshots in the evidence folder for OR-006.

## Rollback

Remove the `CLAMAV_HOST` line and merge: uploads go back to "Not scanned yet", nothing breaks. To stop the cost, scale the service to 0 (`aws ecs update-service --cluster beldium-$ENV --service beldium-$ENV-clamav --desired-count 0`) or delete it.

## Known limits

- One scanner task, no standby. While it restarts, uploads are kept as "Not scanned yet" and files are not served as clean. Acceptable for the test phase.
- The image tag `clamav/clamav:stable` moves. For production, pin a specific version or digest after the first successful run.
- ClamAV's default stream limit is 25 MB and the application limit is 10 MB, so no change is needed.
