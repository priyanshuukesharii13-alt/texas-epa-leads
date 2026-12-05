def send_gmail(to_email, subject, body):
    sender_email = "kesharimrpriyanshu@gmail.com"  # Jahan client ka reply aayega
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = f"Priyanshu <{sender_email}>"
    msg["To"] = to_email

    with smtplib.SMTP("smtp-relay.brevo.com", 587) as server:
        server.starttls()
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.sendmail(sender_email, [to_email], msg.as_string())
