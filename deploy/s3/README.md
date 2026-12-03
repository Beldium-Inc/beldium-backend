# Upload bucket browser access (QC-02)

Application documents are posted by the browser straight to the uploads
bucket with a presigned form from the API (`compliance/direct_uploads.py`).
The browser needs the bucket's CORS rule to allow that `POST` from the
frontend's origin. The bucket stays private; the rule only lets a page post a
form the API has already signed for one key.

Keep the origins in step with `CORS_ALLOWED_ORIGINS` in SSM
(`/beldium/<env>/CORS_ALLOWED_ORIGINS`).

```bash
aws s3api put-bucket-cors --bucket beldium-production-uploads --cors-configuration file://deploy/s3/cors-production.json
aws s3api put-bucket-cors --bucket beldium-staging-uploads --cors-configuration file://deploy/s3/cors-staging.json
```

Apply before the backend that ships direct uploads goes live. To switch
direct uploads off without a deploy of code, set `DIRECT_UPLOADS_ENABLED=false`
for the web service; uploads then go through the API as before.
