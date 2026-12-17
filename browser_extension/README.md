# Skyte Browser Handoff for Windows x64

Keep the released Skyte Video Downloader executable in the location you plan to use. Extract the browser handoff ZIP into a folder you can keep. In Chrome open **Manage extensions** and in Edge open **Manage extensions** from the Extensions menu. Turn on **Developer mode**, choose **Load unpacked**, and select the extracted **extension** directory. When installing from a checkout, select **browser_extension**. Copy the ID shown for **Skyte Browser Handoff**. [Chrome installation](https://developer.chrome.com/docs/extensions/get-started/tutorial/hello-world#load-unpacked) · [Edge installation](https://learn.microsoft.com/en-us/microsoft-edge/extensions/getting-started/extension-sideloading)

From PowerShell in the extracted ZIP folder, register the host as your regular Windows user. Use the actual absolute executable path and extension ID. Use **EdgeExtensionId** for Edge. Supply both ID options to register both browsers. From a checkout, run the script at **scripts/register_browser_handoff.ps1**.

```powershell
.\register_browser_handoff.ps1 -Executable 'C:\Apps\skyte-video-downloader-windows-x64.exe' -ChromeExtensionId 'abcdefghijklmnopabcdefghijklmnop'
```

In Skyte, open a challenged page and click **Open in browser**. Complete verification, then start a download offered by the site. In Skyte choose **Pair browser extension** and **Copy pairing code**. In the extension choose **Choose a download**, allow download access, paste the code, and select the download. You can select one that is still in progress. When the file is ready, review its name and destination in Skyte and click **Add to downloads**.

The pairing expires after one hour. Create a fresh pairing after restarting the browser or reloading the extension. If delivery needs a retry, check the Skyte window for a pending offer first. The original download stays in the browser's download folder. Use **Import downloaded file** in Skyte if your browser blocks local extensions or the handoff is unavailable.

Run the registration command again after moving the executable. To uninstall, choose **Remove** for the extension in each browser and remove Skyte's current-user native host registration.

```powershell
.\register_browser_handoff.ps1 -Remove
```
