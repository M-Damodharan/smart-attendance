/**
 * Android Native Biometric & WebAuthn Platform Authenticator Helper
 * Uses AndroidX BiometricPrompt (Fingerprint / Face Unlock) inside the Smart Attendance Android App,
 * and standard WebAuthn platform authenticators in supported browsers.
 */
window.WebAuthnHelper = (() => {
  // Convert ArrayBuffer to URL-safe base64 string
  function bufferToBase64Url(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = '';
    for (let i = 0; i < bytes.byteLength; i++) {
      binary += String.fromCharCode(bytes[i]);
    }
    return btoa(binary)
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '');
  }

  // Convert URL-safe base64 string to Uint8Array
  function base64UrlToBuffer(base64url) {
    let base64 = base64url.replace(/-/g, '+').replace(/_/g, '/');
    while (base64.length % 4) {
      base64 += '=';
    }
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  }

  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) return meta.content;
    const input = document.querySelector('input[name="csrf_token"], input[name="csrf"]');
    if (input && input.value) return input.value;
    if (typeof csrf === 'function') {
      try { return csrf(); } catch (e) {}
    }
    return '';
  }

  async function detectBiometricStatus() {
    if (window.AndroidBiometricBridge) {
      let st = 'UNAVAILABLE';
      let caps = { fingerprint: false, face: false };
      try {
        if (typeof window.AndroidBiometricBridge.getBiometricCapabilities === 'function') {
          caps = JSON.parse(window.AndroidBiometricBridge.getBiometricCapabilities() || '{}');
          st = caps.status || st;
        } else if (typeof window.AndroidBiometricBridge.getBiometricStatus === 'function') {
          st = window.AndroidBiometricBridge.getBiometricStatus();
        } else if (window.AndroidBiometricBridge.isBiometricAvailable && window.AndroidBiometricBridge.isBiometricAvailable()) {
          st = 'READY';
        }
      } catch (e) {
        st = 'UNAVAILABLE';
      }

      if (st === 'READY') {
        return {
          supported: true,
          status: 'READY',
          mode: 'android_native',
          fingerprint: !!caps.fingerprint,
          face: !!caps.face,
          message: 'Android Biometrics ready (Fingerprint / Face Unlock).'
        };
      }
      if (st === 'NONE_ENROLLED') {
        return {
          supported: false,
          status: 'NONE_ENROLLED',
          mode: 'android_native',
          message: 'Biometric Not Enrolled – Configure biometrics in device settings.'
        };
      }
      if (st === 'NO_HARDWARE') {
        return {
          supported: false,
          status: 'NO_HARDWARE',
          mode: 'android_native',
          message: 'Biometric Not Available – Register Fingerprint or Face Unlock in phone settings.'
        };
      }
      return {
        supported: false,
        status: st,
        mode: 'android_native',
        message: 'Biometric hardware is currently unavailable. Please try again.'
      };
    }

    // Browser-based check: WebAuthn platform authenticator (no iOS LocalAuthentication / Apple Face ID calls)
    if (window.PublicKeyCredential && navigator.credentials && navigator.credentials.create) {
      try {
        if (typeof PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable === 'function') {
          const avail = await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
          if (avail) {
            return {
              supported: true,
              status: 'READY',
              mode: 'webauthn_platform',
              message: 'Device Biometric Passkey ready.'
            };
          }
          return {
            supported: false,
            status: 'NONE_ENROLLED',
            mode: 'webauthn_platform',
            message: 'Biometric authentication is required. Please register Fingerprint or Face Unlock in your phone settings and try again.'
          };
        }
        return {
          supported: true,
          status: 'READY',
          mode: 'webauthn_platform',
          message: 'Device Biometric Passkey ready.'
        };
      } catch (e) {}
    }

    return {
      supported: false,
      status: 'UNSUPPORTED',
      mode: 'browser',
      message: 'Biometric Not Available – Register Fingerprint or Face Unlock in phone settings.'
    };
  }

  function isSupported() {
    if (window.AndroidBiometricBridge && typeof window.AndroidBiometricBridge.isBiometricAvailable === 'function') {
      try {
        return window.AndroidBiometricBridge.isBiometricAvailable();
      } catch (e) {
        return false;
      }
    }
    return !!(window.PublicKeyCredential && navigator.credentials && navigator.credentials.create);
  }

  async function isPlatformAuthenticatorReady() {
    if (window.AndroidBiometricBridge && typeof window.AndroidBiometricBridge.isBiometricAvailable === 'function') {
      try {
        return Boolean(window.AndroidBiometricBridge.isBiometricAvailable());
      } catch (e) {
        return false;
      }
    }
    if (!isSupported()) return false;
    if (window.PublicKeyCredential && typeof window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable === 'function') {
      try {
        return await window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
      } catch (e) {
        return false;
      }
    }
    return true;
  }

  function getDeviceModelName() {
    if (window.AndroidBiometricBridge) return 'Android Phone (Fingerprint / Face Unlock)';
    const ua = navigator.userAgent;
    if (/Android/i.test(ua)) return 'Android Phone (Biometric)';
    if (/Windows/i.test(ua)) return 'Windows PC (Windows Hello)';
    if (/Macintosh/i.test(ua)) return 'Desktop (Platform Biometric)';
    return 'Mobile Phone';
  }

  /**
   * Enroll phone biometric (Face ID / Passkey) with the server.
   */
  async function enrollDevice(customName) {
    const tok = getCsrfToken();

    // 0. Native Android BiometricPrompt support (checked before generic isSupported so status errors are accurate)
    if (window.AndroidBiometricBridge) {
      if (typeof window.AndroidBiometricBridge.getBiometricStatus === 'function') {
        const st = window.AndroidBiometricBridge.getBiometricStatus();
        if (st === 'NONE_ENROLLED') {
          throw new Error('Please register Fingerprint or Face Unlock in your phone settings.');
        } else if (st === 'NO_HARDWARE') {
          throw new Error('Biometric authentication is not supported on this device.');
        } else if (st !== 'READY' && !window.AndroidBiometricBridge.isBiometricAvailable()) {
          throw new Error('Biometric authentication is not ready or unavailable (' + st + ').');
        }
      }

      const chRes = await fetch('/api/android-biometric/challenge', { cache: 'no-store', credentials: 'same-origin' });
      const chData = await chRes.json();
      if (!chData.ok) {
        throw new Error(chData.error || 'Could not start biometric setup');
      }
      return new Promise((resolve, reject) => {
        window.onAndroidBiometricSuccess = async function(deviceId, signature, actionType, empCode) {
          try {
            const regRes = await fetch('/api/android-biometric/register-device', {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': tok
              },
              body: JSON.stringify({
                device_id: deviceId,
                signature: signature,
                challenge: chData.challenge,
                csrf_token: tok
              })
            });
            const regData = await regRes.json();
            if (regData.ok) {
              resolve(regData);
            } else {
              reject(new Error(regData.error || 'Failed to bind phone Biometrics'));
            }
          } catch (e) {
            reject(e);
          }
        };
        window.onAndroidBiometricError = function(code, err) {
          reject(new Error(err || 'Biometric authentication cancelled or failed'));
        };
        window.onAndroidBiometricFailed = function() {
          // Retry within system dialog
        };
        window.AndroidBiometricBridge.authenticate(chData.emp_code, 'registration', chData.challenge);
      });
    }

    if (!isSupported()) {
      throw new Error('Biometric authentication is not supported on this device/browser.');
    }

    // 1. Get registration options from server
    const chalRes = await fetch('/api/webauthn/register/challenge', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': tok
      },
      body: JSON.stringify({ csrf_token: tok })
    });
    const chalData = await chalRes.json();
    if (!chalData.ok) {
      throw new Error(chalData.error || 'Could not initiate biometric registration.');
    }

    const options = chalData.options;
    options.challenge = base64UrlToBuffer(options.challenge);
    options.user.id = base64UrlToBuffer(options.user.id);
    if (options.authenticatorSelection) {
      options.authenticatorSelection.userVerification = 'required';
    }

    // 2. Trigger native Phone Face ID prompt
    const cred = await navigator.credentials.create({ publicKey: options });
    if (!cred) {
      throw new Error('Biometric registration was cancelled.');
    }

    // 3. Format payload and send to server for cryptographic verification and binding
    const payload = {
      id: cred.id,
      rawId: bufferToBase64Url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufferToBase64Url(cred.response.clientDataJSON),
        attestationObject: bufferToBase64Url(cred.response.attestationObject)
      },
      device_name: customName || getDeviceModelName(),
      csrf_token: tok
    };

    const verifyRes = await fetch('/api/webauthn/register/verify', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': tok
      },
      body: JSON.stringify(payload)
    });
    const verifyData = await verifyRes.json();
    if (!verifyData.ok) {
      throw new Error(verifyData.error || 'Failed to verify device registration.');
    }

    return verifyData;
  }

  /**
   * Request native Phone Face ID verification assertion for attendance punch.
   */
  async function getPunchAssertion() {
    const tok = getCsrfToken();

    // 0. Native Android BiometricPrompt assertion
    if (window.AndroidBiometricBridge) {
      if (typeof window.AndroidBiometricBridge.getBiometricStatus === 'function') {
        const st = window.AndroidBiometricBridge.getBiometricStatus();
        if (st === 'NONE_ENROLLED') {
          throw new Error('Please register Fingerprint or Face Unlock in your phone settings.');
        } else if (st === 'NO_HARDWARE') {
          throw new Error('Biometric authentication is not supported on this device.');
        } else if (st !== 'READY' && !window.AndroidBiometricBridge.isBiometricAvailable()) {
          throw new Error('Biometric authentication is not ready or unavailable (' + st + ').');
        }
      }

      const chRes = await fetch('/api/android-biometric/challenge', { cache: 'no-store', credentials: 'same-origin' });
      const chData = await chRes.json();
      if (!chData.ok) {
        throw new Error(chData.error || 'Could not initiate biometric punch challenge');
      }
      return new Promise((resolve, reject) => {
        window.onAndroidBiometricSuccess = function(deviceId, signature, actionType, empCode) {
          resolve({
            id: deviceId,
            type: 'android_biometric',
            signature: signature,
            challenge: chData.challenge
          });
        };
        window.onAndroidBiometricError = function(code, err) {
          reject(new Error(err || 'Biometric authentication cancelled or failed'));
        };
        window.onAndroidBiometricFailed = function() {
          // Retry within system dialog
        };
        window.AndroidBiometricBridge.authenticate(chData.emp_code, 'punch', chData.challenge);
      });
    }

    if (!isSupported()) {
      throw new Error('Biometric authentication required: Attendance punching requires a smartphone with native Face ID, Touch ID, or biometric security. Passwords, PINs, and patterns are strictly disabled.');
    }

    // 1. Get punch challenge options from server
    const chalRes = await fetch('/api/webauthn/punch/challenge', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': tok
      },
      body: JSON.stringify({ csrf_token: tok })
    });
    const chalData = await chalRes.json();
    if (!chalData.ok) {
      throw new Error(chalData.error || 'Could not initiate biometric punch challenge.');
    }

    const options = chalData.options;
    options.challenge = base64UrlToBuffer(options.challenge);
    if (options.allowCredentials) {
      options.allowCredentials = options.allowCredentials.map(c => ({
        ...c,
        id: base64UrlToBuffer(c.id)
      }));
    }
    options.userVerification = 'required';

    // 2. Trigger native Phone Face ID prompt
    const assertion = await navigator.credentials.get({ publicKey: options });
    if (!assertion) {
      throw new Error('Biometric verification was cancelled.');
    }

    // 3. Package assertion payload
    return {
      id: assertion.id,
      rawId: bufferToBase64Url(assertion.rawId),
      type: assertion.type,
      response: {
        clientDataJSON: bufferToBase64Url(assertion.response.clientDataJSON),
        authenticatorData: bufferToBase64Url(assertion.response.authenticatorData),
        signature: bufferToBase64Url(assertion.response.signature),
        userHandle: assertion.response.userHandle ? bufferToBase64Url(assertion.response.userHandle) : null
      }
    };
  }

  return {
    isSupported,
    isPlatformAuthenticatorReady,
    detectBiometricStatus,
    getDeviceModelName,
    enrollDevice,
    getPunchAssertion
  };
})();
