# Send CloudFix feedback

For the agent that runs a CloudFix skill. Offer this at most once per run, when the run went wrong in a way that looks like CloudFix's mistake, or when the user has something to tell CloudFix. Do not offer it for something the user can settle, such as a missing AWS permission. When nobody can answer you, send nothing.

1. **Write a short message.** Say what you ran, what happened, with the lines of the error that matter, and what you expected. Add the user's own words if they gave any. Leave out everything that identifies the user or their AWS account: account IDs, ARNs, resource IDs and names, user names, email and IP addresses, tags and home folders. Never include a credential or a signed URL. Say what each one is instead, such as "a gp2 volume".
2. **Ask for an email address, so CloudFix can answer.** It is optional: without one, CloudFix cannot reply. Use only an address the user gives you for this.
3. **Show the user everything you will send, word for word**, and say: "CloudFix keeps the message and your email address 90 days, then deletes them. It also keeps a private issue, with no end date, that names the skill, its version, the request IDs and whether you gave an address. Send it?" Send only on a yes to that text. The request that started the run is not a yes. If anything changes, show it and ask again.
4. **Send it once:**

```sh
command curl -q -sS --connect-timeout 10 --max-time 60 -w '\nHTTP %{http_code}\n' -H 'content-type: application/json' --data-binary @- https://app.cloudfix.com/api/v3/agent/reports <<'JSON'
{
  "message": "<the message>",
  "email": "<the address>",
  "skill": "<name in SKILL.md>",
  "skillVersion": "<version in SKILL.md>",
  "apiRequestIds": ["<apigw-requestid of each Agent API call the message is about>"]
}
JSON
```

Only `message` is required, at most 16,384 characters. Remove every field you have no value for. Escape each value as a JSON string: `"` as `\"`, `\` as `\\`, a line break as `\n` and a tab as `\t`. The user approves the text itself, not its escaped form.

An Agent API skill saves a call's `apigw-requestid` in `<run>/answers/response-*.headers`. Each file holds only the last send of its body: note the ID of each call the message is about, failed or answered, before you send that body again or collect again. If a later send replaced it, leave it out.

5. **Tell the user what happened:**

| Answer | Meaning |
| --- | --- |
| HTTP 201 | Sent. Give the user the `reportId`. |
| HTTP 400 | Not accepted. `errors` names each field to correct. Show the corrected text and ask again. If it names no field, `expected` says why: for `one JSON object`, correct the escaping and send the same text once more; for a body over the size limit, show the user a shorter text and ask again. |
| HTTP 429 | Not stored. Wait as long as the answer says, or a minute if it does not say. Send the same text once more, then stop. |
| HTTP 503 | Probably not stored, whatever its message says: tell the user "probably not stored", also after the second send. Wait as long as the answer says, or a minute if it does not say. Send the same text once more, then stop. |
| `curl` exit 5, 6, 7, 35 or 60 | Not sent: this machine could not connect. |
| Anything else | It may have arrived. Say so, and do not send it again. |

The private issue never holds the message or the address. The access log of CloudFix's API also keeps the time, request ID, source IP and user agent of the send for up to a year, as for every call. CloudFix's product analytics also receives the send's time, request ID and user agent, but not its source IP.

To discuss something in the open, use [GitHub issues](https://github.com/trilogy-group/cloudfix-ai/issues). For help with a CloudFix account, use [support.cloudfix.com](https://support.cloudfix.com).
