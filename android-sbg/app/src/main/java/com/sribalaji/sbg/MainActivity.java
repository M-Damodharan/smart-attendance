package com.sribalaji.sbg;

import android.Manifest;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.GeolocationPermissions;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.ProgressBar;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;
import androidx.biometric.BiometricManager;
import androidx.biometric.BiometricPrompt;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout;
import android.webkit.JavascriptInterface;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.security.MessageDigest;
import javax.crypto.KeyGenerator;
import java.util.UUID;
import java.util.concurrent.Executor;

public class MainActivity extends AppCompatActivity {

    private static final String PREFS_NAME = "sbg_prefs";
    private static final String KEY_SERVER_URL = "server_url";
    private static final String DEFAULT_SERVER_URL = "https://smart-attendance-one-omega.vercel.app";
    private static final int PERMISSION_REQUEST_CODE = 1001;

    private WebView webView;
    private SwipeRefreshLayout swipeRefresh;
    private ProgressBar progressBar;
    private ValueCallback<Uri[]> fileUploadCallback;
    private SharedPreferences prefs;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        webView = findViewById(R.id.webView);
        swipeRefresh = findViewById(R.id.swipeRefreshLayout);
        progressBar = findViewById(R.id.progressBar);

        setupCookies();
        setupWebView();
        setupSwipeRefresh();
        checkAndRequestPermissions();

        loadServerUrl();
    }

    private void setupCookies() {
        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            cookieManager.setAcceptThirdPartyCookies(webView, true);
        }
    }

    private void setupWebView() {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setGeolocationEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUserAgentString(settings.getUserAgentString() + " SBG-AndroidApp/2.0.0");
        webView.addJavascriptInterface(new AndroidBiometricBridge(), "AndroidBiometricBridge");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String url = request.getUrl().toString();
                if (url.startsWith("https://") || url.startsWith("http://127.0.0.1") || url.startsWith("http://localhost")) {
                    if (url.contains("maps.google.com") || url.contains("goo.gl/maps")) {
                        Intent mapIntent = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
                        startActivity(mapIntent);
                        return true;
                    }
                    return false;
                }
                // Block insecure deep-link / file:// / javascript: schemes
                return true;
            }

            private int retryCount = 0;
            private static final int MAX_AUTO_RETRIES = 3;

            @Override
            public void onPageFinished(WebView view, String url) {
                retryCount = 0;
                swipeRefresh.setRefreshing(false);
                progressBar.setVisibility(View.GONE);
                CookieManager.getInstance().flush();
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    swipeRefresh.setRefreshing(false);
                    if (retryCount < MAX_AUTO_RETRIES) {
                        retryCount++;
                        Toast.makeText(MainActivity.this, "Connecting to SBG Cloud (waking up server, attempt " + retryCount + " of " + MAX_AUTO_RETRIES + ")...", Toast.LENGTH_SHORT).show();
                        webView.postDelayed(() -> webView.reload(), 3500);
                    } else {
                        showConnectionErrorDialog();
                    }
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                if (newProgress < 100) {
                    progressBar.setVisibility(View.VISIBLE);
                    progressBar.setProgress(newProgress);
                } else {
                    progressBar.setVisibility(View.GONE);
                }
            }

            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    // Automatically grant camera and microphone access to web app
                    request.grant(request.getResources());
                });
            }

            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback callback) {
                // Grant geolocation access
                callback.invoke(origin, true, false);
            }

            @Override
            public boolean onShowFileChooser(WebView webView, ValueCallback<Uri[]> filePathCallback,
                                           WebChromeClient.FileChooserParams fileChooserParams) {
                if (fileUploadCallback != null) {
                    fileUploadCallback.onReceiveValue(null);
                }
                fileUploadCallback = filePathCallback;

                Intent intent = fileChooserParams.createIntent();
                try {
                    startActivityForResult(intent, 2001);
                } catch (Exception e) {
                    fileUploadCallback = null;
                    return false;
                }
                return true;
            }
        });

        // Enable native file downloads (e.g. attendance documents, reports)
        webView.setDownloadListener((url, userAgent, contentDisposition, mimetype, contentLength) -> {
            try {
                android.app.DownloadManager.Request request = new android.app.DownloadManager.Request(Uri.parse(url));
                if (mimetype != null && !mimetype.isEmpty()) {
                    request.setMimeType(mimetype);
                }
                String cookies = CookieManager.getInstance().getCookie(url);
                if (cookies != null) {
                    request.addRequestHeader("cookie", cookies);
                }
                request.addRequestHeader("User-Agent", userAgent);
                request.setDescription("Downloading SBG Attendance Document...");
                String filename = android.webkit.URLUtil.guessFileName(url, contentDisposition, mimetype);
                request.setTitle(filename);
                request.allowScanningByMediaScanner();
                request.setNotificationVisibility(android.app.DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                request.setDestinationInExternalPublicDir(android.os.Environment.DIRECTORY_DOWNLOADS, filename);
                android.app.DownloadManager dm = (android.app.DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                if (dm != null) {
                    dm.enqueue(request);
                    Toast.makeText(MainActivity.this, "Downloading " + filename + " to Downloads folder...", Toast.LENGTH_LONG).show();
                }
            } catch (Exception e) {
                try {
                    Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
                    startActivity(intent);
                } catch (Exception ex) {
                    Toast.makeText(MainActivity.this, "Download failed: " + ex.getMessage(), Toast.LENGTH_SHORT).show();
                }
            }
        });

        // Long press header/screen area to open server settings if needed
        webView.setOnLongClickListener(v -> {
            showServerConfigDialog();
            return true;
        });
    }

    private void setupSwipeRefresh() {
        swipeRefresh.setColorSchemeResources(R.color.accent, R.color.primary);
        swipeRefresh.setOnRefreshListener(() -> webView.reload());
    }

    private void checkAndRequestPermissions() {
        String[] permissions = {
                Manifest.permission.CAMERA,
                Manifest.permission.ACCESS_FINE_LOCATION,
                Manifest.permission.ACCESS_COARSE_LOCATION
        };

        boolean needsPermission = false;
        for (String perm : permissions) {
            if (ContextCompat.checkSelfPermission(this, perm) != PackageManager.PERMISSION_GRANTED) {
                needsPermission = true;
                break;
            }
        }

        if (needsPermission) {
            ActivityCompat.requestPermissions(this, permissions, PERMISSION_REQUEST_CODE);
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, @NonNull String[] permissions, @NonNull int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == PERMISSION_REQUEST_CODE) {
            webView.reload();
        }
    }

    private void loadServerUrl() {
        String serverUrl = prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL);
        // Automatically migrate stale trycloudflare or onrender URLs to the Vercel production server
        if (serverUrl.contains("trycloudflare.com") || serverUrl.contains("onrender.com")) {
            serverUrl = DEFAULT_SERVER_URL;
            prefs.edit().putString(KEY_SERVER_URL, DEFAULT_SERVER_URL).apply();
        }
        webView.loadUrl(serverUrl);
    }

    private void showServerConfigDialog() {
        AlertDialog.Builder builder = new AlertDialog.Builder(this);
        builder.setTitle("SBG Server Settings");
        builder.setMessage("Configure the Smart Attendance server address (Cloudflare tunnel or Wi-Fi IP):");

        final EditText input = new EditText(this);
        input.setText(prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL));
        builder.setView(input);

        builder.setPositiveButton("Connect", (dialog, which) -> {
            String newUrl = input.getText().toString().trim();
            if (!newUrl.isEmpty()) {
                if (!newUrl.startsWith("http://") && !newUrl.startsWith("https://")) {
                    newUrl = "https://" + newUrl;
                }
                prefs.edit().putString(KEY_SERVER_URL, newUrl).apply();
                webView.loadUrl(newUrl);
                Toast.makeText(MainActivity.this, "Connecting to " + newUrl, Toast.LENGTH_SHORT).show();
            }
        });

        builder.setNeutralButton("Reset Default", (dialog, which) -> {
            prefs.edit().putString(KEY_SERVER_URL, DEFAULT_SERVER_URL).apply();
            webView.loadUrl(DEFAULT_SERVER_URL);
            Toast.makeText(MainActivity.this, "Reset to " + DEFAULT_SERVER_URL, Toast.LENGTH_SHORT).show();
        });

        builder.setNegativeButton("Cancel", (dialog, which) -> dialog.cancel());
        builder.show();
    }

    private void showConnectionErrorDialog() {
        String currentUrl = prefs.getString(KEY_SERVER_URL, DEFAULT_SERVER_URL);
        new AlertDialog.Builder(this)
                .setTitle("Unable to Connect")
                .setMessage("Could not connect to SBG server at:\n" + currentUrl + "\n\nPlease ensure your device is connected to the internet (Mobile Data or Wi-Fi) and the SBG server is active.")
                .setPositiveButton("Retry", (dialog, which) -> webView.reload())
                .setNeutralButton("Change Server URL", (dialog, which) -> showServerConfigDialog())
                .setNegativeButton("Reset Default", (dialog, which) -> {
                    prefs.edit().putString(KEY_SERVER_URL, DEFAULT_SERVER_URL).apply();
                    webView.loadUrl(DEFAULT_SERVER_URL);
                })
                .setCancelable(true)
                .show();
    }

    @Override
    public void onBackPressed() {
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == 2001) {
            if (fileUploadCallback != null) {
                Uri[] results = null;
                if (resultCode == RESULT_OK && data != null) {
                    if (data.getData() != null) {
                        results = new Uri[]{data.getData()};
                    } else if (data.getClipData() != null) {
                        int count = data.getClipData().getItemCount();
                        results = new Uri[count];
                        for (int i = 0; i < count; i++) {
                            results[i] = data.getClipData().getItemAt(i).getUri();
                        }
                    }
                }
                fileUploadCallback.onReceiveValue(results);
                fileUploadCallback = null;
            }
        } else {
            super.onActivityResult(requestCode, resultCode, data);
        }
    }

    public class AndroidBiometricBridge {

        @JavascriptInterface
        public boolean isBiometricAvailable() {
            try {
                BiometricManager biometricManager = BiometricManager.from(MainActivity.this);
                // Strict Biometrics Only: Fingerprint & Device Face Unlock. NO DEVICE_CREDENTIAL (PIN/Pattern/Password).
                int canAuth = biometricManager.canAuthenticate(
                        BiometricManager.Authenticators.BIOMETRIC_STRONG |
                        BiometricManager.Authenticators.BIOMETRIC_WEAK
                );
                return canAuth == BiometricManager.BIOMETRIC_SUCCESS;
            } catch (Exception e) {
                return false;
            }
        }

        @JavascriptInterface
        public String getBiometricStatus() {
            try {
                BiometricManager biometricManager = BiometricManager.from(MainActivity.this);
                // Strict Biometrics Only: Fingerprint & Device Face Unlock. NO DEVICE_CREDENTIAL (PIN/Pattern/Password).
                int canAuth = biometricManager.canAuthenticate(
                        BiometricManager.Authenticators.BIOMETRIC_STRONG |
                        BiometricManager.Authenticators.BIOMETRIC_WEAK
                );
                switch (canAuth) {
                    case BiometricManager.BIOMETRIC_SUCCESS:
                        return "READY";
                    case BiometricManager.BIOMETRIC_ERROR_NO_HARDWARE:
                        return "NO_HARDWARE";
                    case BiometricManager.BIOMETRIC_ERROR_HW_UNAVAILABLE:
                        return "HW_UNAVAILABLE";
                    case BiometricManager.BIOMETRIC_ERROR_NONE_ENROLLED:
                        return "NONE_ENROLLED";
                    case BiometricManager.BIOMETRIC_ERROR_SECURITY_UPDATE_REQUIRED:
                        return "SECURITY_UPDATE_REQUIRED";
                    default:
                        return "UNAVAILABLE";
                }
            } catch (Exception e) {
                return "ERROR: " + e.getMessage();
            }
        }

        @JavascriptInterface
        public String getBiometricCapabilities() {
            String status = getBiometricStatus();
            PackageManager pm = getPackageManager();
            boolean hasFingerprint = pm.hasSystemFeature(PackageManager.FEATURE_FINGERPRINT);
            boolean hasFace = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                    && pm.hasSystemFeature(PackageManager.FEATURE_FACE);
            return String.format(
                    "{\"status\":\"%s\",\"fingerprint\":%s,\"face\":%s}",
                    status.replace("\"", ""),
                    hasFingerprint ? "true" : "false",
                    hasFace ? "true" : "false"
            );
        }

        @JavascriptInterface
        public boolean isDeviceCompromised() {
            String tags = Build.TAGS;
            if (tags != null && tags.contains("test-keys")) {
                return true;
            }
            String[] suPaths = {
                "/system/bin/su", "/system/xbin/su", "/sbin/su",
                "/data/local/xbin/su", "/data/local/bin/su",
                "/system/app/Superuser.apk", "/system/app/Magisk.apk"
            };
            for (String p : suPaths) {
                if (new File(p).exists()) {
                    return true;
                }
            }
            return false;
        }

        @JavascriptInterface
        public String getDeviceHardwareId() {
            ensureAndroidKeystoreKey();
            return getOrCreateHardwareToken();
        }

        @JavascriptInterface
        public void authenticate(final String empCode, final String actionType, final String challenge) {
            runOnUiThread(() -> {
                try {
                    if (isDeviceCompromised()) {
                        String safeErr = "Security Policy Violation: Attendance cannot be marked on a rooted or compromised device.";
                        String js = String.format("if(window.onAndroidBiometricError){window.onAndroidBiometricError(-3, '%s', '%s');}",
                                safeErr, actionType != null ? actionType : "");
                        webView.evaluateJavascript(js, null);
                        return;
                    }
                    ensureAndroidKeystoreKey();
                    BiometricManager biometricManager = BiometricManager.from(MainActivity.this);
                    // Check biometric hardware and enrollment strictly (NO PIN/Pattern/Password allowed)
                    int canAuth = biometricManager.canAuthenticate(
                            BiometricManager.Authenticators.BIOMETRIC_STRONG |
                            BiometricManager.Authenticators.BIOMETRIC_WEAK
                    );

                    if (canAuth != BiometricManager.BIOMETRIC_SUCCESS) {
                        String errMsg;
                        if (canAuth == BiometricManager.BIOMETRIC_ERROR_NONE_ENROLLED) {
                            errMsg = "Biometric Not Enrolled – Configure biometrics in device settings.";
                        } else if (canAuth == BiometricManager.BIOMETRIC_ERROR_NO_HARDWARE) {
                            errMsg = "Biometric Not Available – Register Fingerprint or Face Unlock in phone settings.";
                        } else if (canAuth == BiometricManager.BIOMETRIC_ERROR_HW_UNAVAILABLE) {
                            errMsg = "Biometric hardware is currently busy or unavailable. Please try again in a few moments.";
                        } else {
                            errMsg = "Biometric Not Available – Register Fingerprint or Face Unlock in phone settings.";
                        }
                        String safeErr = errMsg.replace("'", "\\'");
                        String js = String.format("if(window.onAndroidBiometricError){window.onAndroidBiometricError(-2, '%s', '%s');}",
                                safeErr, actionType != null ? actionType : "");
                        webView.evaluateJavascript(js, null);
                        return;
                    }

                    Executor executor = ContextCompat.getMainExecutor(MainActivity.this);
                    BiometricPrompt biometricPrompt = new BiometricPrompt(MainActivity.this, executor, new BiometricPrompt.AuthenticationCallback() {
                        @Override
                        public void onAuthenticationError(int errorCode, @NonNull CharSequence errString) {
                            super.onAuthenticationError(errorCode, errString);
                            String safeErr = errString.toString().replace("'", "\\'");
                            String js = String.format("if(window.onAndroidBiometricError){window.onAndroidBiometricError(%d, '%s', '%s');}",
                                    errorCode, safeErr, actionType != null ? actionType : "");
                            webView.evaluateJavascript(js, null);
                        }

                        @Override
                        public void onAuthenticationSucceeded(@NonNull BiometricPrompt.AuthenticationResult result) {
                            super.onAuthenticationSucceeded(result);
                            String deviceId = getOrCreateHardwareToken();
                            String signature = generateHardwareSignature(empCode, challenge, deviceId);
                            String js = String.format("if(window.onAndroidBiometricSuccess){window.onAndroidBiometricSuccess('%s', '%s', '%s', '%s');}",
                                    deviceId, signature, actionType != null ? actionType : "", empCode != null ? empCode : "");
                            webView.evaluateJavascript(js, null);
                        }

                        @Override
                        public void onAuthenticationFailed() {
                            super.onAuthenticationFailed();
                            String js = String.format("if(window.onAndroidBiometricFailed){window.onAndroidBiometricFailed('%s');}",
                                    actionType != null ? actionType : "");
                            webView.evaluateJavascript(js, null);
                        }
                    });

                    String title = "registration".equalsIgnoreCase(actionType)
                            ? "Bind Phone Biometrics"
                            : "Attendance Biometrics";
                    String subtitle = "Employee: " + (empCode != null && !empCode.isEmpty() ? empCode : "Staff");
                    String desc = "registration".equalsIgnoreCase(actionType)
                            ? "Scan fingerprint or face unlock to link this phone to your account."
                            : "Scan fingerprint or face unlock to verify attendance punch.";

                    BiometricPrompt.PromptInfo.Builder builder = new BiometricPrompt.PromptInfo.Builder()
                            .setTitle(title)
                            .setSubtitle(subtitle)
                            .setDescription(desc)
                            .setAllowedAuthenticators(
                                    BiometricManager.Authenticators.BIOMETRIC_STRONG |
                                    BiometricManager.Authenticators.BIOMETRIC_WEAK
                            )
                            .setNegativeButtonText("Cancel");

                    biometricPrompt.authenticate(builder.build());
                } catch (Exception e) {
                    String safeErr = (e.getMessage() != null ? e.getMessage() : "Authentication exception").replace("'", "\\'");
                    String js = String.format("if(window.onAndroidBiometricError){window.onAndroidBiometricError(-1, '%s', '%s');}",
                            safeErr, actionType != null ? actionType : "");
                    webView.evaluateJavascript(js, null);
                }
            });
        }
    }

    private void ensureAndroidKeystoreKey() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
                ks.load(null);
                if (!ks.containsAlias("sbg_device_hw_key")) {
                    KeyGenerator kg = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
                    kg.init(new KeyGenParameterSpec.Builder(
                            "sbg_device_hw_key",
                            KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                            .build());
                    kg.generateKey();
                }
            }
        } catch (Exception ignored) {
        }
    }

    private String getOrCreateHardwareToken() {
        String token = prefs.getString("sbg_device_hardware_token", null);
        if (token == null || token.isEmpty()) {
            token = "sbg_hw_" + UUID.randomUUID().toString().replace("-", "");
            prefs.edit().putString("sbg_device_hardware_token", token).apply();
        }
        return token;
    }

    private String generateHardwareSignature(String empCode, String challenge, String deviceId) {
        try {
            String raw = (empCode != null ? empCode : "") + ":" +
                         (challenge != null ? challenge : "") + ":" +
                         (deviceId != null ? deviceId : "") + ":sbg_salt_2026";
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] hash = digest.digest(raw.getBytes(StandardCharsets.UTF_8));
            StringBuilder hexString = new StringBuilder();
            for (byte b : hash) {
                String hex = Integer.toHexString(0xff & b);
                if (hex.length() == 1) hexString.append('0');
                hexString.append(hex);
            }
            return hexString.toString();
        } catch (Exception e) {
            return "sig_" + System.currentTimeMillis();
        }
    }
}
