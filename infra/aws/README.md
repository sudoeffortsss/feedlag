# The pipeline on AWS

One command builds it, one takes it down again.

| what | why |
|---|---|
| one `t4g.small`, always on | runs the cluster (k3s) and Prometheus |
| two `t4g.small` spare machines | run the workers. They are cheap because AWS may take them back at any time. The group then starts another one, and it joins by itself |
| a queue, a table, a bucket | the work to do, the ledger, and every raw line from npm. None of them is on a machine, so losing a machine loses no update |
| a role for one GitHub workflow | it can put out one version and send no other command |
| a budget | a mail when a month has cost more than you wanted |

No machine has an open port, and nobody has a long-lived key.

## Build it

You need `tofu`, the `aws` command with a login, and a MongoDB address.

1. The settings. They stay in your home folder, not in this repository:

   ```sh
   mkdir -p ~/.feedlag-aws
   cat > ~/.feedlag-aws/feedlag.tfvars <<'END'
   account_id  = "123456789012"
   alert_email = "you@example.com"
   image       = "ghcr.io/you/feedlag@sha256:..."
   END
   ```

2. The three secrets, by hand and once. This way they are never in a file here, in the state or in
   your shell's history. The first two commands wait for you to paste something and do not show it:

   ```sh
   { read -rs uri && printf %s "$uri"; } | aws ssm put-parameter --type SecureString \
     --name /feedlag/mongo-uri --value file:///dev/stdin
   { read -rs token && printf %s "$token"; } | aws ssm put-parameter --type SecureString \
     --name /feedlag/image-token --value file:///dev/stdin
   openssl rand -hex 32 | tr -d '\n' | aws ssm put-parameter --type SecureString \
     --name /feedlag/people-key --value file:///dev/stdin
   ```

   - `mongo-uri` is the address of the database, with its password.
   - `image-token` lets the machines fetch the image from GitHub while it is private. Make a
     [classic token](https://github.com/settings/tokens/new?scopes=read:packages&description=feedlag-aws)
     with `read:packages` and nothing else, for as many days as you need it. GitHub's packages accept
     no other kind. If the image is public, leave this one out.
   - `people-key` hides the names of npm's maintainers in our records. With another key the same
     person gets another code, so keep it for as long as you keep the records.

3. Build:

   ```sh
   cd infra/aws
   tofu init -backend-config=path=$HOME/.feedlag-aws/terraform.tfstate
   tofu apply -var-file=$HOME/.feedlag-aws/feedlag.tfvars
   ```

A shell on the main machine, without a port or a key:

```sh
aws ssm start-session --target "$(tofu output -raw main_machine)"
```

Its start-up log is in `/var/log/cloud-init-output.log`. The status page is not on the internet
either. Ask for its address there, and bring it to your own machine through the same kind of session:

```sh
kubectl -n feedlag get service status -o jsonpath='{.spec.clusterIP}'     # on the main machine
aws ssm start-session --target "$(tofu output -raw main_machine)" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters host=10.43.1.2,portNumber=80,localPortNumber=8080          # on yours
```

Then it is at http://localhost:8080.

## Release from GitHub

AWS has to know exactly which workflow it may trust. In repositories made after July 15, 2026 that
name has two numbers in it. This prints it, ready for the settings:

```sh
gh api repos/you/feedlag --jq '"github_subject = \"repo:" + .owner.login + "@" + (.owner.id | tostring)
  + "/" + .name + "@" + (.id | tostring) + ":environment:production\""' >> ~/.feedlag-aws/feedlag.tfvars
```

Apply again, and tell GitHub where to go:

```sh
gh api --method PUT repos/you/feedlag/environments/production
gh variable set RELEASE_ROLE --body "$(tofu output -raw release_role)"
gh variable set MAIN_MACHINE --body "$(tofu output -raw main_machine)"
```

From then on, `gh workflow run release` puts out whatever is on `main`. What happens on the machine
is in `release/roll.py`.

## If the workers do not come

```sh
aws autoscaling describe-scaling-activities --auto-scaling-group-name feedlag-workers \
  --max-items 3 --query 'Activities[].[StatusCode, StatusMessage]' --output text
```

says why. If the account may not have spare machines, add `spare = false` and `workers = 1` to the
settings and apply again.

## Take it down

```sh
tofu destroy -var-file=$HOME/.feedlag-aws/feedlag.tfvars
aws ssm delete-parameters --names /feedlag/mongo-uri /feedlag/image-token /feedlag/people-key \
  /feedlag/join-word
```

Then delete the token on GitHub as well. If you released from there, also run
`gh variable delete RELEASE_ROLE` and `gh variable delete MAIN_MACHINE`, or the next release will
look for a machine that is gone.

This also deletes everything that was collected on AWS. The records are in MongoDB and stay there.
With `throwaway = false` the table stays, and so does a bucket that has files in it. The command then
ends with an error that says so.

## What it costs

About $2.66 a day in us-east-1, at AWS's public prices of December 2026. MongoDB is extra.

| what | dollars a day |
|---|---|
| the main machine | 0.40 |
| two spare machines, at what they cost on December 26 | 0.37 |
| a public address for each of the three | 0.36 |
| 36 GB of disk | 0.09 |
| queue, ledger and raw files, for 126,250 updates | 1.35 |
| workers asking an empty queue, at most | 0.08 |

126,250 a day is npm's average over 37 days, worked out from the numbers in its feed. What they cost
is counted, not guessed:

```sh
python infra/aws/cost.py release/tapes/2026-12-26-one-hour.jsonl.gz
```

plays an hour of real traffic through all the programs, on a stand-in for AWS, and counts every
request. A million updates come to $10.70. Of that, $5.14 is one habit: a worker writes one file to S3
for each update, and S3 charges for every file, however small. With ten records in a file it would be
about $0.90. That is not done yet. The order would have to stay as it is now: first the file, then the
ledger, then the message off the queue. The other way round, a crash in between loses a raw record,
and the ledger says that all is well.

## What has been tried, and what has not

`make infra` builds all of this on a stand-in for AWS, runs the pipeline's own code against it with
a worker's role, checks that this role can do nothing more, and takes it down again. The stand-in
starts no machines. So the start scripts have been checked for mistakes, but they have never run,
and none of this has been on a real account yet.

## Good to know

- 2 GB is the least k3s asks for on its main machine, and that is all a `t4g.small` has. The C++
  scheduler with every npm package in memory does not fit next to it.
- The files in `k8s/`, `monitor/` and `release/roll.py` go to the main machine once, when it is new.
  To bring newer ones, replace it. A new main machine starts with the `image` in your settings, so
  first write the version there that is running now. Otherwise everything goes back to the first
  one, without a word:

  ```sh
  kubectl -n feedlag get deployment worker -o jsonpath='{..image}'     # on the main machine
  tofu apply -replace=aws_instance.main -var-file=$HOME/.feedlag-aws/feedlag.tfvars
  gh variable set MAIN_MACHINE --body "$(tofu output -raw main_machine)"
  ```

  The workers follow by themselves. No update is lost. Prometheus starts with an empty history.
- When an alarm in `monitor/` rings, it turns red on Prometheus' own page and it stops a release.
  It does not send anybody a mail.
- A machine that AWS took back would stay on the cluster's list for good. `forget-machines.sh`
  takes it off after it has been silent for ten to twenty minutes.
