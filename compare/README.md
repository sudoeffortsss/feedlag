# The same work on Google and on Azure

The pipeline runs on AWS. This answers one question about the other two: if a worker ran there, how
fast would it start, how fast would it work, and what would a million updates cost?

`job.py` is the work: an hour of recorded npm traffic through the whole pipeline, in memory and on a
clock that jumps. It prints when it is up, when it is ready, and what it did in one minute.
`measure.py` starts it, reads its log and stops it. It does that in the same way everywhere, with the
commands in `places.toml`, and it can do it on this machine too.

| | starts in | loads in | updates a second | a million updates | runs |
|---|---|---|---|---|---|
| local | 0.03 s | 0.15 s | 5,124 |  | 5 |
| google | | | | | 0 |
| azure | | | | | 0 |

`python -m compare.measure show` makes this table from `results.jsonl`. The first row is a laptop
with an Apple processor, five runs of 20 seconds, and is only there to show that the measuring works.
The other two are empty because they have not been measured yet. They need an account.

## Measure a cloud

1. On GitHub, run the workflow `compare`. It builds the image and prints its name. Make the package
   public, so that both clouds can fetch it.
2. Build the place, and log in with its command line tool (`gcloud auth application-default login`
   and `gcloud auth login`, or `az login`):

   ```sh
   cd infra/google   # or infra/azure, with -var subscription=...
   tofu init -backend-config=path=$HOME/.feedlag-google/terraform.tfstate
   tofu apply -var project=... -var image=ghcr.io/you/feedlag-compare@sha256:...
   ```

3. `python -m compare.measure run google --times 5`, from the top of the repository.
4. `tofu destroy` with the same `-var`s.

## How to read it

- *Starts in* counts from the moment we ask until Python runs. What the cloud's command line tool
  needs for itself is measured with a harmless question and taken off.
- It does not mean the same thing in both. Google copies the image when it is deployed, so later
  starts find it there. On Azure a start can include fetching the image.
- *A million updates* is the price of one processor and 2 GiB for as long as that takes, with the
  machine busy all the time and without any free allowance. Real workers mostly wait for npm.
- Every run also reports a fingerprint of the traffic and of the records that came out. If two runs
  differ in either, `measure.py` refuses to put them in one table.
