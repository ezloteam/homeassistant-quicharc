# QuicHarc for Home Assistant

Remote access to your Home Assistant through your Ezlo account. The QuicHarc app on your phone connects straight to Home Assistant over QUIC, and through a relay when a direct connection isn't possible. A browser can reach Home Assistant through Ezlo's servers, optionally behind the Ezlo sign-in. Nothing needs to be opened on your router.

## Requirements

- Home Assistant 2026.4 or later (OS, Container or Core) on 64-bit Linux, x86_64 or ARM (aarch64).
- An Ezlo account with Home Assistant remote access. Without it, Home Assistant shows a repair saying the account needs a subscription, with a link to get one.
- The `my` integration, which `default_config:` includes. Sign in with Ezlo returns through my.home-assistant.io.

## Installation

**Home Assistant 2026.11 and later**, with the built-in **Marketplace**:
1. Open **Marketplace** in the sidebar. Adding a repository by its link needs a GitHub connection: if the Marketplace asks, connect your GitHub account (it shows a code to enter at github.com/login/device).
2. **Add from link**: `https://github.com/ezloteam/homeassistant-quicharc`. The Marketplace recognises it as an integration.
3. Open **QuicHarc**, install it, and restart Home Assistant.

**Home Assistant 2026.10 and earlier**, with [HACS](https://hacs.xyz):
1. HACS → three-dot menu → **Custom repositories**: add `https://github.com/ezloteam/homeassistant-quicharc`, type **Integration**.
2. Search for **QuicHarc**, download it, and restart Home Assistant.

By hand: copy `custom_components/quicharc` into your Home Assistant `config/custom_components/` and restart.

### Updates

Installed with the Marketplace or HACS, QuicHarc is updated there. Installed any other way (by hand, or by an Ezlo app through Home Assistant's Downloader), QuicHarc updates itself: **Settings → Updates** shows **QuicHarc** when a new release is out. It checks GitHub at start and every 6 hours, and offers only full releases, never a pre-release, never an older version, and never one that needs a newer Home Assistant than yours.

Installing downloads the release from GitHub over HTTPS and checks it completely before anything changes. Then it swaps the new version in as one step, so a failed or interrupted download leaves the running version as it was. The version it replaced stays next to it as `custom_components/quicharc.previous`. The new version runs after Home Assistant restarts, and a repair offers the restart. To go back, call `quicharc.roll_back_update` and restart.

With **Install QuicHarc updates automatically** on (in QuicHarc's settings; off unless an Ezlo app turned it on), a new release is installed as soon as it's found. Home Assistant then restarts in the night, at a random time between 03:00 and 05:00 in its own time zone. If Ezlo is about to stop accepting the running version (within a day) or already has, it restarts right away. Either way you get a notification.

## Setup

**Settings → Devices & services → Add integration → QuicHarc**:
1. **Sign in with Ezlo.** If my.home-assistant.io asks for your Home Assistant's address, enter the one you use to open Home Assistant.
2. **Home Assistant owner:** the Home Assistant user that your own devices and Ezlo's cloud services act as.
3. **HTTP settings:** so Home Assistant sees the real address of remote visitors (for IP bans, login notifications and logs), QuicHarc can trust its own connection to Home Assistant (`use_x_forwarded_for` with `trusted_proxies: [127.0.0.1, ::1]`). Home Assistant applies HTTP settings when it restarts, so you can restart right away (the default) or later. If Home Assistant can't use the change, it's undone.

QuicHarc then downloads its agent, checks its signature, registers this Home Assistant with your Ezlo account and connects.

## Using it

- **Your phone:** sign in to the QuicHarc app with the same Ezlo account. Each new device appears as a repair, **{device} wants remote access**, where you approve or deny it and choose the Home Assistant user it acts as. To pair devices signed in with your own Ezlo account without being asked, turn on **Approve my own devices automatically** under the integration's options > Settings (off by default). Deleting a device's token in your Home Assistant profile, or the **QuicHarc: Revoke device** action, removes its access.
- **Sharing:** in the integration's options, **Share this home** invites someone, such as a family member. You name them and get a one-time code to send. They enter it in the QuicHarc app under **Join a home** with their own Ezlo account. The code works for 7 days and is shown only once. Each of their devices still asks for your approval as a repair, named with the invite ("anna@example.com, invited as Anna"). **People you've shared with** lists them and the open invites. Removing someone ends their remote access at once and unpairs their devices; withdrawing an invite stops its code working. A home has at most 10 open invites and 20 people.
- **Your own domain:** in the integration's options, **Use your own domain** lets you reach Home Assistant at a name you own, such as `ha.example.com`, instead of `<home id>.quicharc.ezlo.com`. Enter it, create the CNAME and TXT records it shows at your DNS provider, and choose **Check now**; QuicHarc also checks by itself, every minute for the first hour and then every 10 minutes, and gets the certificate. Once it's active, the Web access URL and Home Assistant's external URL (when QuicHarc manages it) use your domain, and webhooks and the Ezlo sign-in work the same there. Use a subdomain: a bare domain can't point here. One domain per home; **Stop using this domain** goes back to the QuicHarc address.
- **Backups:** QuicHarc adds **Ezlo cloud** as a backup location under **Settings → System → Backups**, for manual and automatic backups. Ezlo cloud only stores encrypted backups: keep encryption on for it (the default) and keep your encryption key safe, because nobody, Ezlo included, can restore a backup without it. Backups are kept for 90 days. Your most recent backup is always kept, whatever its age. Each home can hold up to 50 GB; past that, the oldest go first. On a new installation, add QuicHarc with the same Ezlo account and your backups appear under Ezlo cloud, including those made by the Home Assistant it replaces; restore from there with your encryption key. Backups of a deleted or replaced home are kept for 90 days too. The integration's diagnostics show how much of the allowance is used.
- **Web access** (switch, off by default): lets a browser reach Home Assistant through Ezlo at the address the **Web access URL** sensor shows (`https://<home id>.quicharc.ezlo.com`). Home Assistant's own login still protects it. While it's on, Home Assistant's external URL is set to that address, so webhook URLs (IFTTT, mobile_app and other integrations) and links work away from home; an external URL you set yourself (DuckDNS, your own domain) is kept, as is Home Assistant Cloud's remote URL while Nabu Casa remote access is on, and turning web access off or removing QuicHarc clears only the address QuicHarc wrote.
- **Require Ezlo sign-in for web access** (switch, off by default): browsers must also sign in with your Ezlo account before they reach Home Assistant's login. Turning it on applies at once; turning it off applies within seconds. Webhooks (`/api/webhook/...`) never need the Ezlo sign-in, so they keep working with it on; the Web access URL sensor shows the webhook address.
- **Ezlo device sync** (switch, off by default): lets Ezlo's cloud see and control your Home Assistant devices. Ezlo's cloud gets a Home Assistant token only while this switch is on, for its own user "Ezlo device sync" (not an administrator), and the token lasts 30 days before it's replaced. Turning it off removes your Home Assistant devices from Ezlo, and Ezlo scenes and automations that use them stop working for good, so it asks first: the switch raises a repair, and only confirming it there withdraws Ezlo's access and deletes its token. A restart, reload or update never turns it off. If Ezlo still has sync on but this Home Assistant doesn't allow it (for example after restoring an older backup), Ezlo gets no access and a repair asks you to allow it or turn it off.
- **Notifications:** with Ezlo device sync on, `notify.quicharc` sends a notification to your phone through Ezlo. The QuicHarc device's **Notification** event entity records only that one was sent, never its text, so notification text stays out of Home Assistant's history; Ezlo device sync fetches it within 10 minutes. Renaming a device in the Ezlo app renames it here too, through the `quicharc.rename` service. In the same way, `quicharc.update_area` (create, rename or delete an area, or put a device or entity in one) and `quicharc.automation_config` (read, save or delete an automation, as Home Assistant's automation editor does) let the Ezlo app and the Ezlo property platform make those changes. Only an administrator or Ezlo device sync may use these services.
- **Status:** the integration's device shows **Remote access** (Ready, or why not: needs a subscription, subscription ended, sign in again, update required, home removed, clock is wrong, can't reach the service), the agent, the connection to Ezlo, its round-trip time, the active path to your devices (local, direct or relay), the number of connected devices, whether Home Assistant sees real client addresses, and the **Web access URL** while web access is on and usable.

## Repairs

QuicHarc raises a repair, under **Settings → System → Repairs**, when it needs you:
- **Free Ezlo remote access ends on <date>**, two weeks before an account's free first year ends; the Remote access sensor shows **Free until** that date for the whole year. Subscribe in the Ezlo app to keep remote access; the repair goes away once you have.
- **Ezlo remote access needs a subscription**, or **subscription ended**, with a link to subscribe or renew. QuicHarc reconnects by itself a few minutes after the account has access.
- **Restart Home Assistant for QuicHarc**, when the HTTP settings changed. Submit to restart.
- **Set QuicHarc's proxy settings in Home Assistant**, when your configuration can't be changed automatically. It shows what to add.
- **This home's identity is in use on another installation**, when a restored backup or a cloned machine runs with the same remote access identity. Choose whether this installation or the other one keeps remote access.
- **Your domain isn't working**, when your own domain's DNS records changed (for example the CNAME record was removed) or its certificate couldn't be issued. Web access uses the QuicHarc address until it's fixed; the repair says what's wrong.
- **Ezlo cloud only stores encrypted backups**, when a backup to Ezlo cloud wasn't encrypted, with how to turn encryption on. It goes away after the next encrypted backup.
- **QuicHarc's home was removed**, when Ezlo no longer has this installation's home, usually because a restored backup or a cloned machine of this Home Assistant set up QuicHarc since. Delete QuicHarc and add it again to use remote access here.
- **Update QuicHarc for a newer remote access agent**, when Ezlo recommends a newer agent than this version of the integration runs. Remote access keeps working; update the integration when convenient.
- **Update QuicHarc to restore remote access**, when Ezlo no longer accepts this version. Remote access stays off until you update the integration and restart Home Assistant.
- Also: the agent isn't running or failed verification, this machine isn't supported, or Home Assistant's clock is wrong.

## Network

QuicHarc's agent runs next to Home Assistant and only makes outgoing connections to Ezlo. All direct connections from your devices share one UDP port, chosen at random in 49152–65535 the first time and then kept. To make direct connections from outside your home possible, the agent asks your router to forward that port to it (PCP, then NAT-PMP, then UPnP-IGD), with a lease of a few minutes that it renews while it runs and removes when it stops. If your router doesn't answer, nothing changes and connections go through the relay.

## Privacy

QuicHarc always sends Ezlo's support team what it does, so problems can be diagnosed without asking you to read logs; there is no option to turn it off.
- **Where:** `https://ot.ezlo.com`, Ezlo's telemetry service.
- **What:** traces of sign-in, registration, the agent's download, start and restarts, device pairing, the switches, the HTTP settings change, notifications and repairs; QuicHarc's own log messages at INFO and above; counters of agent restarts, pairings and open repairs. The agent sends its own connection telemetry.
- **Identified by:** the QuicHarc and Home Assistant versions, this installation's Home Assistant instance id, and the Ezlo home, device and user ids.
- **Never:** tokens, keys, cookies, passwords, email addresses, device names, notification text, or any Home Assistant entity, state, dashboard or camera data. IP addresses in log messages are cut to their network (/24 or /48).

The integration's diagnostics download lists what this installation sends and how much was sent, queued or dropped.

## Removing

Delete the integration under **Settings → Devices & services**. QuicHarc removes the tokens it created for your devices and Ezlo's services, unregisters this Home Assistant from your Ezlo account, and deletes this installation's remote access key and the agent's files (`.quicharc` in your configuration folder). Backups made before that still contain the key; the newest installation using a key wins, and the other one stops and asks you.

## Support

Report problems at [github.com/ezloteam/homeassistant-quicharc/issues](https://github.com/ezloteam/homeassistant-quicharc/issues). Attach the integration's diagnostics download; it holds no tokens or passwords.

## License

This software is subject to the terms of the "Ezlo Available Source License Agreement" (EASL); see [LICENSE](LICENSE).
