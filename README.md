# Web portal

This repository documents the product. It does not contain the site, Terraform, or the local queue app yet.

The public site is a static HTTPS website on AWS. The queue is stored and run by a separate local Python app. On a period, that app uploads the latest queue to the site on S3 as `status.json`, and the homepage draws it.

- [What the product is](docs/overview.md)
- [How the repository is laid out](docs/repository.md), including the stacks, structures, and frameworks the code is written in

The local product the runner calls lives in the directory `interview_helper_mux`. These pages name that directory. They describe the portal.

## Private speakers page

`./scripts/run.sh speakers` opens a page at `http://127.0.0.1:8791` for hearing each person on a recording and correcting who they are: rename, merge, split, undo, and saving or forgetting a voice. Only this computer can open it, and it is never uploaded to the site. It can run next to the queue. The data belongs to the product, see `docs/pipeline/transcription/speaker-registry.md` there. Changes are used the next time that recording is made into an episode.

## AWS services

- **Route 53** registers the domain and holds the hosted zone and records that point the domain at CloudFront.
- **ACM** issues the certificate in `us-east-1`, which is where CloudFront reads certificates.
- **S3** holds the private site, including `status.json`, the latest queue.
- **CloudFront** serves the site over HTTPS with an origin access control. The latest queue is served from S3 so a periodic overwrite is what visitors see.

The local Python app is the store and the queue. It uploads the latest queue on a period. The site does not use DynamoDB, API Gateway, Lambda, or CloudWatch. Logging from the local app is stdout on that machine.

## IAM policies

The IAM user for the access key in `config/secrets/secrets.env` needs these AWS managed policies:

- `AmazonRoute53FullAccess`
- `AmazonS3FullAccess`
- `AWSCertificateManagerFullAccess`
- `CloudFrontFullAccess`

`AWSCertificateManagerFullAccess` includes the service-linked role ACM creates. No other policy is required for this site.
