# The pipeline on AWS

One command builds it, one takes it down again.

| what | why |
|---|---|
| one `t4g.small`, always on | runs the cluster (k3s) and Prometheus |
| two `t4g.small` spare machines | run the workers. They are cheap because AWS may take them back at any time. The group then starts another one, and it joins by itself |
| a queue, a table, a bucket | the work to do, the ledger, and every raw line from npm. None of them is on a machine, so losing a machine loses no update |
| a role for GitHub | what runs on `main` can put out one version with it, name alarms that do not count while it does, and send no other command |
| a budget | a mail when a month has cost more than you wanted |
| a small function | looks at all this from outside every ten minutes, and mails when something stands still |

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
   - `people-key` hides the names of npm's maintainers in the records. With another key the same
     person gets another code, so keep it for as long as you keep the records.

3. Build:

   ```sh
   cd infra/aws
   ./pack-outside.sh
   tofu init -backend-config=path=$HOME/.feedlag-aws/terraform.tfstate
   tofu apply -var-file=$HOME/.feedlag-aws/feedlag.tfvars
   ```

   `pack-outside.sh` puts the small function into one file.

4. AWS asks `alert_email` whether it wants the alarms. Click the link in that mail and the button on
   the page it opens, then ring one on purpose and see whether it arrives. Only a change sends a mail,
   so it is set to OK first:

   ```sh
   for state in OK ALARM; do
     aws cloudwatch set-alarm-state --alarm-name feedlag-NobodyLooked --state-value $state \
       --state-reason "only a test"
   done
   ```

   The link is good for two days. After that, apply again and AWS sends a new one. An alarm that was
   ringing before you clicked does not call again, so look once, an hour after building. All five have
   to say OK:

   ```sh
   aws cloudwatch describe-alarms --alarm-name-prefix feedlag- --output text \
     --query 'MetricAlarms[].[AlarmName, StateValue]'
   ```

A shell on the main machine, without a port or a key:

```sh
aws ssm start-session --target "$(tofu output -raw main_machine)"
```

There you are not root: `sudo less /var/log/cloud-init-output.log` shows how it started, and `kubectl`
needs `sudo` and its full name. The status page is not on the internet either. Ask for its address
there, and bring it to your own machine through the same kind of session:

```sh
sudo /usr/local/bin/kubectl -n feedlag get service status -o jsonpath='{.spec.clusterIP}'
```

Then on yours, with the address you got:

```sh
aws ssm start-session --target "$(tofu output -raw main_machine)" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters host=10.43.1.2,portNumber=80,localPortNumber=8080
```

It is at http://localhost:8080 now.

## Release from GitHub

AWS has to know exactly whom it may trust: whatever runs on `main` in this one repository. Another
branch or a pull request gets nothing. Many people name an environment here instead. On GitHub's free
plan a private repository cannot have one, and without rules of its own it keeps no branch out.

Repositories made after July 15, 2026 have two numbers in their name. This prints it, ready for the
settings:

```sh
gh api repos/you/feedlag --jq '"github_subject = \"repo:" + .owner.login + "@" + (.owner.id | tostring)
  + "/" + .name + "@" + (.id | tostring) + ":ref:refs/heads/main\""' >> ~/.feedlag-aws/feedlag.tfvars
```

Apply again, and tell GitHub where to go:

```sh
gh variable set RELEASE_ROLE --body "$(tofu output -raw release_role)"
gh variable set MAIN_MACHINE --body "$(tofu output -raw main_machine)"
```

From then on, `gh workflow run release` puts out whatever is on `main`. What happens on the machine
is in `release/roll.py`.

## Who notices when the main machine dies

The alarms in `monitor/` do not: they run on that machine. They mail nobody either. They turn red on
Prometheus' own page, and all but one of them stop a release. So every ten minutes a small function
that is on none of the machines (`src/feedlag/outside.py`) looks at the table and the bucket. It asks
four things:

- How long ago did anybody read npm's feed?
- How long has an update been due without a worker taking it?
- How many updates are unfinished? If the database refuses everything at once, for example because the
  login has no rights there, the workers try each update, fail, and put it off again. So nothing is
  ever overdue, and only this number grows. In a hundred minutes on the real feed at night it was
  never above 162, and 414 right after a break.
- Of the lines that were kept 10 to 40 minutes ago, how many does the ledger not know?

The limits are in `outside.tf`. This is how it behaves:

- One bad look says nothing yet, two make an alarm. An alarm makes one mail. There is no second one
  about the same thing until it was fine in between. One accident can touch two or three of them.
- The poller runs on the main machine, so when that dies nobody reads the feed. The mail leaves 30 to
  42 minutes later, if CloudWatch does what its manual says. Nobody has measured it.
- When the function itself is silent, there is an alarm for that too, within the hour.
- An update whose message the queue has lost stays overdue until somebody puts it back: `feedlag
  parked` lists it, `feedlag retry` puts it back. Until then that alarm says nothing about others.
- It cannot write to the table, and it cannot read the secrets or the records.
- A release does not touch it. After a change in `src/feedlag`, pack and apply again, or it goes on
  with the old code.

It runs 4,320 times in 30 days. The runs, the timer, the alarms and the mails stay inside what AWS
gives away every month: 1,000,000 runs, 14,000,000 wake-ups, 10 metrics, 10 alarms, 1,000 mails
([Lambda](https://aws.amazon.com/lambda/pricing/),
[EventBridge](https://aws.amazon.com/eventbridge/pricing/),
[CloudWatch](https://aws.amazon.com/cloudwatch/pricing/),
[SNS](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonSNS/current/us-east-1/index.json),
read between December 23 and 26, 2026). What it reads is not free. That is part of the sum under
[What it costs](#what-it-costs).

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

For its price a `t4g.small` may use a fifth of its two processors. When it needs more, AWS takes 4
cents for each hour of a processor. If all three machines never rested, that would be $4.61 a day on
top. `cpu_credits = "standard"` in the settings rules it out, but then a new machine starts at a fifth
of its speed, and has to unpack everything with that.

126,250 a day is npm's average over 37 days, worked out from the numbers in its feed. What they cost
is counted, not guessed:

```sh
python -m infra.aws.cost release/tapes/2026-12-26-one-hour.jsonl.gz
```

plays an hour of real traffic through all the programs, on a stand-in for AWS, and counts every
request. A million updates come to $10.67. Of that, $5.14 is for files written to S3, and $4.75 of it is
one habit: a worker writes one file for each update, and S3 charges for every file, however small.

Files that several records share were tried and left out again. Records waited up to five seconds
for each other, and nobody went on before the file was there. Three workers that each ask npm once a
second got 3.3 records into a file, and never more than six. For a million updates S3 went from
$5.15 to $1.82, and an update took three seconds longer. But Amazon Data Firehose does that job for
less. It takes $0.029 for a gigabyte and counts at least 5 KB for each record. At the sizes of the
first night that is about $0.21, where a file for each record cost $4.75 and shared ones $1.43. This
last part is worked out from the price list and not tried.

Whatever writes them, the order has to stay: first the copy, then the ledger, then the message off the
queue. The other way round, a crash in between loses a copy, and the ledger says that all is well.
`python -m drills kill-worker --hasty` shows it.

## What has been tried, and what has not

`make infra` builds all of this on a stand-in for AWS, runs the pipeline's own code against it with
a worker's role, checks that this role can do nothing more, and takes it down again. It does the
same with the small function. The stand-in starts no machines and rings no alarms. So the start
scripts have never run from beginning to end. Their middle part, which waits for the rights and
fetches the keys, does run in the tests, against a made-up `aws` command. The rest has only been
checked for mistakes. The alarms listen to the right numbers, but no mail has ever come. And none of
this has been on a real account yet.

## Good to know

- MongoDB's free size holds 512 MB, counted without compression and with the indexes. The 8,605 records
  of the first hours on the real feed took 16 KB each on average, and a few took more than a megabyte.
  So about 33,000 fit. At the pace of that night it is full after some fifteen hours, and on a working
  day, when twice as many updates come in, after about eight. Nothing is lost then, but nothing gets
  finished either.
- At the very first start the worker machines have not joined yet, so the workers may all start on the
  main machine, and Kubernetes never moves them. Once all machines are there,
  `sudo /usr/local/bin/kubectl -n feedlag delete pod -l program=worker` makes them start again and
  spread.
- 2 GB is the least k3s asks for on its main machine, and that is all a `t4g.small` has. So that
  machine gets 2 GB of swap as well. Only k3s can use it, Kubernetes keeps feedlag's programs in
  memory. The C++ scheduler with every npm package in memory does not fit next to all this.
- The files in `k8s/`, `monitor/` and `release/roll.py` go to the main machine once, when it is new.
  To bring newer ones, replace it. A new main machine starts with the `image` in your settings, so
  first write the version there that is running now. Otherwise everything goes back to the first
  one, without a word. The main machine says which one it is:

  ```sh
  sudo /usr/local/bin/kubectl -n feedlag get deployment worker -o jsonpath='{..image}'
  ```

  And then on your own machine:

  ```sh
  tofu apply -replace=aws_instance.main -var-file=$HOME/.feedlag-aws/feedlag.tfvars
  gh variable set MAIN_MACHINE --body "$(tofu output -raw main_machine)"
  ```

  The workers follow by themselves. No update is lost. Prometheus starts with an empty history.
- A machine that AWS took back would stay on the cluster's list for good. `forget-machines.sh`
  takes it off after it has been silent for ten to twenty minutes.
