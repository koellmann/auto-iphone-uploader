# Uploads from this PC

YouTube and Instagram can take the finished file straight from this PC through
their official APIs, without the iPhone. TikTok always goes through the phone.
Each account chooses its way: one you sign in here uploads from the PC, every
other account keeps using the phone.

You review and confirm the text in the editor as before. **Post now** and
**Schedule** then use the right way for each account.

| | YouTube | Instagram |
|---|---|---|
| Post now | from the PC | from the PC |
| Schedule | from the PC, into YouTube's own scheduler | stays on the phone (the API has no scheduler) |
| Uploads a day | 100 for each Google project | the number Instagram reports for the account (its pages say 50 and 100) |
| Facebook and Threads | not affected | **not shared**; the API has no option for it |

## Connect YouTube (once)

Google's **Personal mode** needs the fewest steps: no app review, no warning
page, and the sign-in does not end after 7 days.

1. Sign in to Google with the account that owns the channel. Open
   <https://console.cloud.google.com/auth/overview/personal>.
2. Choose **Desktop app** as the application type, accept the terms and press
   **Continue**. In **OAuth client created**, press **Download JSON**.
3. Open
   <https://console.cloud.google.com/apis/library/youtube.googleapis.com>, check
   that the same project is chosen at the top, and press **Enable**.
4. Make sure the channel's name or handle is in `.state/accounts.json` under
   `youtube`. In PowerShell, in the app folder:

   ```powershell
   python scripts/direct_upload.py signin youtube --client "C:\path\client_secret.json"
   ```

   Your browser opens. Choose the channel and allow both permissions.
5. Delete the downloaded JSON file; the app keeps an encrypted copy.

For another channel run `signin youtube` again. In Personal mode only the Google
account that made the project can sign in, so a channel on another Google
account needs its own steps 1 to 5.

**If Google refuses the channel** (its help page does not say whether Personal
mode covers Brand Accounts), make a normal project instead: **Google Auth
Platform > Get started**, audience **External**, then **Audience > Publish
app**, then **Clients > Create client > Desktop app > Download JSON**. Do not
leave it on **Testing**: there every sign-in ends after 7 days. Google shows an
"unverified app" page once; it is your own app.

A sign-in also ends when you remove the app from your Google account or do not
use it for six months.

## Connect Instagram (once)

The account must be a professional account (business or creator) and linked to a
Facebook Page you manage. No app review is needed for your own account.

1. Open <https://developers.facebook.com/apps/creation/>. Enter a name and press
   **Next**. Choose the use case **Manage messaging & content on Instagram** and
   press **Next**. Choose **I don't want to connect a business portfolio yet**,
   press **Next** to the end, then **Go to dashboard**.
2. In **Dashboard**, open **Customize the Manage messaging and content on
   Instagram use case**, choose **API setup with Facebook Login** and press
   **Add all required permissions**.
3. Open **App settings > Basic**. It shows the **App ID** and the **App
   secret**.
4. Make sure the user name is in `.state/accounts.json` under `instagram`. Then:

   ```powershell
   python scripts/direct_upload.py signin instagram
   ```

   Type the App ID and the secret (the secret stays hidden). Your browser opens;
   tick the Page and the Instagram account. All accounts from `accounts.json`
   that this sign-in manages are connected at once.
5. After the first post, open its link in a private browser window. Meta says
   that what an app makes in Development mode can be seen only by people with a
   role on the app. If the Reel does not open there, press **Publish** in the
   app's left menu, then **Publish** again.

The app keeps a Page token made from a 60-day token. Meta gives such a token no
end date, so there is no monthly sign-in. It can still end, for example when you
change your Facebook password, remove the app or lose your role on the Page. A system user's token
also has no end date, but it needs a business portfolio and more steps.

**If the browser shows an error about the return address** (`localhost` is
allowed only while the app is in Development mode), open
<https://developers.facebook.com/tools/explorer>, choose your app, add
`instagram_basic`, `instagram_content_publish`, `pages_show_list`,
`pages_read_engagement` and `business_management`, press **Generate Access
Token**, then run `signin instagram --token` and paste it at the hidden prompt.

## Every day

- **One video:** press the button in the editor as always.
- **Many videos:** give a folder, a text file with one path per line, or files.
  New videos join the review queue. Those you confirmed go out one after
  another. Confirm the rest and run the same command again; nothing goes out
  twice.

  ```powershell
  python scripts/direct_upload.py batch "C:\path\to\folder" --post-now
  ```

- `python scripts/direct_upload.py status`, or **Settings > Setup > Extras**,
  shows each account, what is missing and the uploads left today.
- Videos over the daily limit wait and go out by themselves when the limit
  opens again. YouTube's day starts at midnight Pacific Time. The app must be
  open for that.
- `route instagram "<name>" phone` puts an account back on the phone, for
  example to share to Facebook and Threads again.

## What the app does with a file

- **YouTube** gets the original. Upright or square videos of three minutes or
  less become Shorts by themselves, and their first frame becomes the cover. The
  app answers "not made for kids" and "no altered or synthetic content", as the
  phone flow does.
- **Instagram** gets the original when it fits: MP4 or MOV, H.264 or HEVC, 23 to
  60 frames a second, at most 1920 pixels wide, 25 Mbps, 300 MB, 3 seconds to 15
  minutes, AAC sound. When only the packaging is wrong, the app repacks a copy
  with the picture untouched. Otherwise it makes a separate copy: up to 1080
  pixels wide for an upright 4K video, up to the bitrate limit. The original
  never changes.
- `VIDEO_DROP_FFMPEG` and `VIDEO_DROP_FFPROBE` name other programs than the
  `ffmpeg` and `ffprobe` on PATH.

## Never twice

Before the request that puts a video online, the app records it. After a crash
or a lost answer it looks on the account first. It sends again only when the
platform shows the video is not there. When the platform cannot say so within a
day, the app stops and asks you to check. The account behind the sign-in is
compared with `accounts.json` before every upload.

A post counts as out only when the app has read it back: its id, link,
visibility and text. The receipt is a file in `.state/receipts/` and shows in
the editor.

## Sources

[videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert) ·
[video fields](https://developers.google.com/youtube/v3/docs/videos) ·
[quota](https://developers.google.com/youtube/v3/determine_quota_cost) ·
[Google sign-in life](https://developers.google.com/identity/protocols/oauth2#expiration) ·
[audience and Personal mode](https://support.google.com/cloud/answer/15549945) ·
[Shorts](https://support.google.com/youtube/answer/15424877) ·
[Instagram publishing](https://developers.facebook.com/docs/instagram-platform/content-publishing) ·
[Reel limits](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media) ·
[Page tokens](https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived) ·
[app modes](https://developers.facebook.com/docs/development/build-and-test/app-modes)
