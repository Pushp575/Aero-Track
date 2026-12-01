# AeroTrack

**A hybrid cloud air-quality monitoring, alerting and forecast-verification service on Google Cloud.**
UCS531 Cloud Computing project, Thapar Institute of Engineering and Technology, Patiala (session 2026-27).

- Live dashboard (Compute Engine VM): http://136.115.35.27 (`http://136.115.35.27.sslip.io`)
- Live dashboard (Firebase Hosting CDN): https://aerotrack-515414.web.app
- Report: [`docs/AeroTrack_Report.pdf`](docs/AeroTrack_Report.pdf)
- Team: Shivansh Sharma (1024030732), Ishaan Bhalla (1024030950), Pushp Batheja (1024030941)

AeroTrack records hourly air quality and weather for **117 Indian cities**, keeps the history, sends push alerts when a
city's US AQI crosses a harmful level, serves a public dashboard from an Always Free **Compute Engine (`e2-micro`) VM**
(with Firebase Hosting CDN fallback), and **scores its own stored forecasts against independent ground-station
measurements** using serverless **Cloud Run functions**.

![Architecture](docs/architecture.png)

## Cloud services used (GCP vs. AWS comparison)

| Role | Google Cloud (used in AeroTrack) | AWS equivalent | What breaks without it |
|---|---|---|---|
| Compute (VM, IaaS) | Compute Engine (`e2-micro` VM + Nginx + Ops Agent) | EC2 | No persistent web host or IaaS server layer |
| Compute (functions, FaaS) | Cloud Run functions (7) | Lambda | Always-on worker compute needed for hourly/daily jobs |
| Scheduling | Cloud Scheduler (3 jobs) | EventBridge Scheduler | No automatic hourly ingestion or daily evaluation/archiving |
| Database | Cloud Firestore | DynamoDB | No history or forecast-vs-actual comparison |
| Object storage | Cloud Storage | S3 | No daily CSV archive deliverable |
| Hosting and CDN | Firebase Hosting | S3 + CloudFront | No managed HTTPS edge CDN |
| Push messaging | Firebase Cloud Messaging | SNS | No browser push alerts |
| Authentication | Firebase Authentication | Cognito | Dataset downloads would be public |
| Secrets and IAM | Secret Manager, Cloud IAM (9 service accounts) | Secrets Manager, IAM | Key in code or overly broad permissions |
| Logs and monitoring | Cloud Logging, Cloud Monitoring + Ops Agent | CloudWatch | Missed failures and no VM/function telemetry |
