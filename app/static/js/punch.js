// Punch screen: GPS + Camera Selfie + Phone Face ID (WebAuthn / Passkeys) -> /api/punch
(() => {
  const root = document.getElementById('punch');
  if (!root) return;
  const kind = root.dataset.mode; // "in" | "out"
  const $ = id => document.getElementById(id);
  const video = $('video'), go = $('go'), promptEl = $('prompt'), countEl = $('count'), result = $('result');
  let geo = null, camReady = false, busy = false, isWebAuthnEnrolled = true;

  const setStep = (id, state, text, txtId) => {
    const el = $(id);
    if (el) el.className = 'step ' + state;
    const txt = $(txtId);
    if (txt) txt.textContent = text;
  };

  const refresh = () => {
    go.disabled = busy || !(geo && geo.ok && geo.allowed && camReady);
  };
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // Check employee device enrollment & Android biometric status
  async function checkDeviceStatus() {
    try {
      let bioInfo = { supported: Boolean(window.WebAuthnHelper && window.WebAuthnHelper.isSupported()), status: 'UNSUPPORTED' };
      if (window.WebAuthnHelper && typeof window.WebAuthnHelper.detectBiometricStatus === 'function') {
        bioInfo = await window.WebAuthnHelper.detectBiometricStatus();
      }
      if (!bioInfo.supported) {
        isWebAuthnEnrolled = false;
        const banner = $('device-unregistered-banner');
        if (banner) banner.style.display = 'none';
        if (bioInfo.status === 'NONE_ENROLLED') {
          setStep('st-faceid', 'warn', bioInfo.message || 'Please register Fingerprint or Face Unlock in your phone settings.', 'faceid-text');
        } else if (bioInfo.status === 'NO_HARDWARE' || bioInfo.mode === 'android_native') {
          setStep('st-faceid', 'bad', bioInfo.message || 'Biometric authentication is not supported on this device.', 'faceid-text');
        } else {
          setStep('st-faceid', 'ok', 'Live Camera Face ID ready', 'faceid-text');
        }
        return;
      }
      const res = await fetch('/api/webauthn/status');
      const data = await res.json();
      if (data.ok) {
        let enrolledOnThisDevice = Boolean(data.device_registered);
        if (window.AndroidBiometricBridge && typeof window.AndroidBiometricBridge.getDeviceHardwareId === 'function') {
          const hwId = window.AndroidBiometricBridge.getDeviceHardwareId();
          const creds = Array.isArray(data.credential_ids) ? data.credential_ids : [];
          if (hwId && !creds.includes(hwId)) {
            enrolledOnThisDevice = false;
          }
        }
        isWebAuthnEnrolled = enrolledOnThisDevice;
        const banner = $('device-unregistered-banner');
        if (banner) {
          banner.style.display = isWebAuthnEnrolled ? 'none' : 'block';
        }
        if (isWebAuthnEnrolled) {
          setStep('st-faceid', 'ok', `Biometrics bound to ${data.device_name || 'your phone'}`, 'faceid-text');
        } else if (data.device_registered) {
          setStep('st-faceid', 'warn', `Account bound to ${data.device_name || 'another phone'} — tap Punch to register this device`, 'faceid-text');
        } else {
          setStep('st-faceid', 'warn', 'Phone Biometrics not registered yet', 'faceid-text');
        }
      }
    } catch (e) {
      console.warn('Could not check WebAuthn device status:', e);
    }
  }

  // Geofence & Office Config from DOM
  const officeLat = parseFloat(root.dataset.officeLat) || null;
  const officeLng = parseFloat(root.dataset.officeLng) || null;
  const targetRadius = parseFloat(root.dataset.officeRadius) || 5.0;
  let targetOfficeName = root.dataset.officeName || 'Main Office';
  let allOfficesList = [];
  try {
    allOfficesList = root.dataset.allOffices ? JSON.parse(root.dataset.allOffices) : [];
  } catch (e) {}

  function calcDistanceM(lat1, lon1, lat2, lon2) {
    if (lat1 === null || lon1 === null || lat2 === null || lon2 === null || isNaN(lat1) || isNaN(lon1) || isNaN(lat2) || isNaN(lon2)) return null;
    const R = 6371000;
    const toRad = deg => (deg * Math.PI) / 180;
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
              Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) *
              Math.sin(dLon / 2) * Math.sin(dLon / 2);
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    return R * c;
  }

  function updateGeoCard(dist, acc, isOk, isInside, msg, isError) {
    const distVal = $('live-distance-val');
    const distSub = $('live-distance-sub');
    const accVal = $('live-accuracy-val');
    const accSub = $('live-accuracy-sub');
    const ind = $('geo-status-indicator');
    const pill = $('geo-rule-pill');
    const msgEl = $('geo-live-msg');

    if (distVal) {
      if (dist !== null && dist !== undefined && !isNaN(dist)) {
        distVal.textContent = dist.toFixed(1) + ' m';
        distVal.style.color = isInside ? '#10b981' : '#ef4444';
      } else {
        distVal.textContent = '-- m';
        distVal.style.color = 'var(--text-main)';
      }
    }
    if (distSub) {
      if (isInside) {
        distSub.innerHTML = '<span style="color:#10b981;font-weight:700">✓ Inside 5m permitted area</span>';
      } else if (dist !== null && dist !== undefined && !isNaN(dist)) {
        const diff = (dist - targetRadius).toFixed(1);
        distSub.innerHTML = `<span style="color:#ef4444;font-weight:700">✗ Outside by ${diff} m</span>`;
      } else {
        distSub.textContent = `Permitted: ≤ ${targetRadius} m`;
      }
    }

    if (accVal) {
      if (acc !== null && acc !== undefined && !isNaN(acc)) {
        accVal.textContent = '±' + Math.round(acc) + ' m';
        accVal.style.color = acc <= 100 ? '#10b981' : '#f59e0b';
      } else {
        accVal.textContent = 'Acquiring…';
        accVal.style.color = 'var(--text-main)';
      }
    }
    if (accSub) {
      if (acc !== null && acc !== undefined && !isNaN(acc)) {
        if (acc <= 100) {
          accSub.innerHTML = '<span style="color:#10b981;font-weight:700">✓ GPS Signal Verified</span>';
        } else {
          accSub.innerHTML = '<span style="color:#f59e0b;font-weight:700">⚠️ Weak Signal (±' + Math.round(acc) + 'm)</span>';
        }
      } else {
        accSub.textContent = 'Device GPS';
      }
    }

    if (ind) {
      ind.style.background = isInside ? '#10b981' : (isError ? '#ef4444' : '#f59e0b');
    }
    if (pill) {
      if (isInside) {
        pill.textContent = '✓ 5 Meters Inside Accepted';
        pill.style.background = 'rgba(16,185,129,0.15)';
        pill.style.color = '#059669';
        pill.style.borderColor = 'rgba(16,185,129,0.3)';
      } else {
        pill.textContent = '✗ Attendance Blocked (Outside 5m)';
        pill.style.background = 'rgba(239,68,68,0.15)';
        pill.style.color = '#dc2626';
        pill.style.borderColor = 'rgba(239,68,68,0.3)';
      }
    }
    if (msgEl && msg) {
      const icon = isInside ? '✅' : (isError ? '⚠️' : '📍');
      msgEl.innerHTML = `<span>${icon}</span> <span>${msg}</span>`;
      msgEl.style.color = isInside ? '#10b981' : (isError ? '#ef4444' : 'var(--text-secondary)');
    }
  }

  // ---------- Live GPS Tracking (5m strict geofence + accuracy check)
  let watchId = null;
  let isCheckingGeo = false;

  async function processPosition(lat, lng, accuracy) {
    // 1. Instant client-side distance computation to provide real-time live distance
    let clientDist = null;
    let closestOfficeName = targetOfficeName;
    if (allOfficesList && allOfficesList.length > 0) {
      for (const off of allOfficesList) {
        if (off.lat && off.lng) {
          const d = calcDistanceM(lat, lng, parseFloat(off.lat), parseFloat(off.lng));
          if (clientDist === null || d < clientDist) {
            clientDist = d;
            closestOfficeName = off.name || targetOfficeName;
          }
        }
      }
    } else if (officeLat !== null && officeLng !== null) {
      clientDist = calcDistanceM(lat, lng, officeLat, officeLng);
    }

    // 2. Authoritative server-side evaluation
    try {
      isCheckingGeo = true;
      const res = await postJSON('/api/geo-check', { lat, lng, accuracy });
      geo = res;
      geo.lat = lat;
      geo.lng = lng;
      geo.accuracy = accuracy;

      const retryBtn = $('gps-retry-btn');
      if (!geo.ok) {
        setStep('st-gps', 'bad', geo.error, 'gps-text');
        updateGeoCard(clientDist, accuracy, false, false, geo.error, true);
        if (retryBtn) retryBtn.style.display = 'inline-flex';
      } else if (geo.inside) {
        const offName = geo.office || closestOfficeName || 'Office';
        setStep('st-gps', 'ok', `${offName} · ${geo.distance}m away (±${Math.round(accuracy)}m)`, 'gps-text');
        updateGeoCard(geo.distance, accuracy, true, true, `✓ Inside permitted area (${geo.distance} m from ${offName}). Check-in accepted.`, false);
        if (retryBtn) retryBtn.style.display = 'none';
      } else if (geo.od) {
        setStep('st-gps', 'ok', `On-duty approved (${geo.od_location || 'field'}) · ${geo.distance} m from office`, 'gps-text');
        updateGeoCard(geo.distance, accuracy, true, true, `On-duty approved (${geo.od_location || 'field'}). Check-in allowed.`, false);
        if (retryBtn) retryBtn.style.display = 'none';
      } else {
        const offName = geo.office || closestOfficeName || targetOfficeName;
        const outMsg = `Outside geofence: ${geo.distance} m from ${offName} (allowed: ${geo.radius || 5} m). Physical presence within permitted office area is strictly required.`;
        setStep('st-gps', 'bad', outMsg, 'gps-text');
        updateGeoCard(geo.distance, accuracy, true, false, outMsg, true);
        if (retryBtn) retryBtn.style.display = 'inline-flex';
      }
    } catch (e) {
      console.warn('Geo check request failed:', e);
    } finally {
      isCheckingGeo = false;
      refresh();
    }
  }

  function locate() {
    const retryBtn = $('gps-retry-btn');
    if (retryBtn) retryBtn.style.display = 'none';
    setStep('st-gps', '', 'Acquiring GPS location…', 'gps-text');
    if (!navigator.geolocation) {
      if (retryBtn) retryBtn.style.display = 'inline-flex';
      return setStep('st-gps', 'bad', 'GPS not supported on this device', 'gps-text');
    }

    // Stop any existing watch
    if (watchId !== null) {
      try { navigator.geolocation.clearWatch(watchId); } catch(e){}
      watchId = null;
    }

    let gotFix = false;

    function handlePos(pos) {
      gotFix = true;
      const { latitude: lat, longitude: lng, accuracy } = pos.coords;
      processPosition(lat, lng, accuracy);
    }

    // Resilient 3-tier GPS acquisition:
    // Tier 1: High accuracy satellite GPS (6s timeout, 30s cache)
    navigator.geolocation.getCurrentPosition(
      handlePos,
      err => {
        // Tier 2: Low-accuracy device Wi-Fi/network geolocation fallback (5s timeout, 120s cache)
        if (!gotFix) {
          navigator.geolocation.getCurrentPosition(
            handlePos,
            err2 => {
              // Tier 3: Backend IP Geolocation Fallback
              if (!gotFix) {
                fetch('/api/geo/my-location', { headers: { 'Accept': 'application/json' } })
                  .then(r => r.ok ? r.json() : null)
                  .then(d => {
                    if (d && d.ok && d.lat && d.lng && !gotFix) {
                      gotFix = true;
                      processPosition(d.lat, d.lng, d.accuracy || 150);
                    } else if (!gotFix) {
                      const msg = (err2 && err2.code === 1) || (err && err.code === 1)
                        ? 'Location permission denied — enable GPS in device settings'
                        : 'Could not acquire GPS fix. Please ensure location is enabled and tap Retry GPS.';
                      setStep('st-gps', 'bad', msg, 'gps-text');
                      updateGeoCard(null, null, false, false, msg, true);
                      if (retryBtn) retryBtn.style.display = 'inline-flex';
                    }
                  })
                  .catch(() => {
                    if (!gotFix) {
                      const msg = 'Could not acquire GPS fix. Please ensure location is enabled and tap Retry GPS.';
                      setStep('st-gps', 'bad', msg, 'gps-text');
                      updateGeoCard(null, null, false, false, msg, true);
                      if (retryBtn) retryBtn.style.display = 'inline-flex';
                    }
                  });
              }
            },
            { enableHighAccuracy: false, timeout: 5000, maximumAge: 120000 }
          );
        }
      },
      { enableHighAccuracy: true, timeout: 6000, maximumAge: 30000 }
    );

    // Continuous live tracking
    try {
      watchId = navigator.geolocation.watchPosition(
        pos => {
          const { latitude: lat, longitude: lng, accuracy } = pos.coords;
          processPosition(lat, lng, accuracy);
        },
        err => console.warn('watchPosition update error:', err),
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 5000 }
      );
    } catch (e) {
      console.warn('Could not start watchPosition:', e);
    }
  }
  window.retryGPS = locate;

  // ---------- Camera
  async function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      const msg = 'Camera Permission Denied – Enable camera access (HTTPS required).';
      setStep('st-cam', 'bad', msg, 'cam-text');
      showFaceNotClearModal(msg);
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: 'user', width: { ideal: 640 }, height: { ideal: 480 } },
        audio: false
      });
      video.srcObject = stream;
      await video.play();
      camReady = true;
      setStep('st-cam', 'ok', 'Front camera ready (Step 2)', 'cam-text');
    } catch (e) {
      const msg = 'Camera Permission Denied – Enable camera access.';
      setStep('st-cam', 'bad', msg, 'cam-text');
      showFaceNotClearModal(msg);
    }
    refresh();
  }

  // Face Quality & Clarity Inspection (Darkness, Blur, Blank Screen)
  function analyzeCanvasClarity(canvas) {
    try {
      const ctx = canvas.getContext('2d');
      const w = canvas.width, h = canvas.height;
      const imgData = ctx.getImageData(0, 0, w, h);
      const d = imgData.data;

      let sum = 0, sumSq = 0, count = 0;
      for (let i = 0; i < d.length; i += 16) {
        const lum = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
        sum += lum;
        sumSq += lum * lum;
        count++;
      }
      const mean = count > 0 ? (sum / count) : 0;
      const variance = count > 0 ? (sumSq / count - mean * mean) : 0;
      const stdDev = Math.sqrt(Math.max(0, variance));

      // Calculate edge gradient sharpness & structure
      let edgeSum = 0, edgeMax = 0, edgeCount = 0;
      let edgeValues = [];
      const stride = w * 4;
      for (let y = 1; y < h - 1; y += 4) {
        for (let x = 1; x < w - 1; x += 4) {
          const idx = (y * w + x) * 4;
          const center = 0.299 * d[idx] + 0.587 * d[idx + 1] + 0.114 * d[idx + 2];
          const right = 0.299 * d[idx + 4] + 0.587 * d[idx + 5] + 0.114 * d[idx + 6];
          const down = 0.299 * d[idx + stride] + 0.587 * d[idx + stride + 1] + 0.114 * d[idx + stride + 2];
          const g = Math.abs(center - right) + Math.abs(center - down);
          edgeSum += g;
          if (g > edgeMax) edgeMax = g;
          edgeValues.push(g);
          edgeCount++;
        }
      }
      const sharpness = edgeCount > 0 ? (edgeSum / edgeCount) : 0;
      let edgeStd = 0;
      if (edgeCount > 0) {
        let sumSq = 0;
        for (let i = 0; i < edgeValues.length; i++) {
          const diff = edgeValues[i] - sharpness;
          sumSq += diff * diff;
        }
        edgeStd = Math.sqrt(sumSq / edgeCount);
      }

      // Center face region vs background flanks (Backlight & Shadow Detection)
      let faceSum = 0, faceCount = 0;
      let bgSum = 0, bgCount = 0;
      const xFaceMin = Math.floor(w * 0.38), xFaceMax = Math.floor(w * 0.62);
      const yFaceMin = Math.floor(h * 0.25), yFaceMax = Math.floor(h * 0.65);
      const xBgLeftMax = Math.floor(w * 0.30);
      const xBgRightMin = Math.floor(w * 0.70);

      for (let y = yFaceMin; y < yFaceMax; y += 4) {
        for (let x = xFaceMin; x < xFaceMax; x += 4) {
          const idx = (y * w + x) * 4;
          faceSum += 0.299 * d[idx] + 0.587 * d[idx + 1] + 0.114 * d[idx + 2];
          faceCount++;
        }
      }
      for (let y = yFaceMin; y < yFaceMax; y += 4) {
        for (let x = 0; x < xBgLeftMax; x += 4) {
          const idx = (y * w + x) * 4;
          bgSum += 0.299 * d[idx] + 0.587 * d[idx + 1] + 0.114 * d[idx + 2];
          bgCount++;
        }
        for (let x = xBgRightMin; x < w; x += 4) {
          const idx = (y * w + x) * 4;
          bgSum += 0.299 * d[idx] + 0.587 * d[idx + 1] + 0.114 * d[idx + 2];
          bgCount++;
        }
      }
      const faceMean = faceCount > 0 ? (faceSum / faceCount) : mean;
      const bgMean = bgCount > 0 ? (bgSum / bgCount) : mean;

      const isShadowed = faceMean < 22.0;
      const isBacklit = (faceMean < 36.0 && bgMean > 65.0 && (faceMean / (bgMean + 0.001) < 0.40));
      const isTooDark = mean < 16.0 || isShadowed || isBacklit;
      const isBlank = stdDev < 6.0;
      const isCoveredOrClosed = (sharpness < 2.8 && edgeMax < 24.0) || (sharpness < 2.2 && edgeStd < 2.0);
      const isBlurry = sharpness < 2.0 || isCoveredOrClosed;
      const isClear = !isTooDark && !isBlank && !isBlurry && !isCoveredOrClosed;

      let reason = 'OK';
      if (isCoveredOrClosed) {
        reason = 'Face not clear: Camera lens appears covered or closed. No clear human face detected. Please uncover your camera lens, face good lighting, and try again.';
      } else if (isBacklit) {
        reason = 'Face not clear: Face is in deep shadow or backlit. Facial features are not visible. Please go to a brighter place and face the light directly, then try again.';
      } else if (isShadowed || isTooDark) {
        reason = 'Face not clear: Face is too dark or in shadow (brightness: ' + Math.round(faceMean) + '/255). Please go to a brighter place with good lighting, and try again.';
      } else if (isBlank) {
        reason = 'Face not clear: Camera screen is blank. Please go to a brighter place, face the camera, and try again.';
      } else if (isBlurry) {
        reason = 'Face not clear: Photo is blurry or out of focus. Please go to a brighter place, hold phone steady, and try again.';
      }

      return { isClear, isTooDark, isBlank, isBlurry, isCoveredOrClosed, mean, faceMean, bgMean, stdDev, sharpness, reason };
    } catch (e) {
      return { isClear: true, reason: 'OK' };
    }
  }

  function showFaceNotClearModal(msg) {
    const modal = $('face-not-clear-modal');
    const titleEl = $('face-not-clear-title');
    const msgEl = $('face-not-clear-msg');
    if (modal) {
      const cleanMsg = (msg || 'Face Not Clear – Please look directly at the camera.').replace(/^Face not clear:\s*/i, '');
      const lower = cleanMsg.toLowerCase();
      if (titleEl) {
        if (lower.includes('multiple faces')) titleEl.textContent = 'Multiple Faces Detected';
        else if (lower.includes('no face detected')) titleEl.textContent = 'No Face Detected';
        else if (lower.includes('not matching')) titleEl.textContent = 'Face Not Matching';
        else if (lower.includes('camera permission')) titleEl.textContent = 'Camera Permission Denied';
        else titleEl.textContent = 'Face Not Clear';
      }
      if (msgEl) {
        msgEl.innerHTML = `<span style="font-size:1.02rem;font-weight:800;color:#ef4444;display:block;margin-bottom:6px">⚠️ ${cleanMsg}</span>` +
          `<div style="color:var(--text-muted);font-size:0.83rem">Attendance punch was NOT recorded.</div>`;
      }
      modal.style.display = 'flex';
    }
  }

  function hideFaceNotClearModal() {
    const modal = $('face-not-clear-modal');
    if (modal) modal.style.display = 'none';
    if (video && video.paused) {
      try { video.play(); } catch(e){}
    }
    busy = false;
    refresh();
  }

  const btnTryAgain = $('btn-face-try-again');
  if (btnTryAgain) {
    btnTryAgain.addEventListener('click', hideFaceNotClearModal);
  }

  function grab(w, h, q) {
    const c = document.createElement('canvas'); c.width = w; c.height = h;
    const ctx = c.getContext('2d');
    if (video && video.videoWidth > 0 && video.videoHeight > 0) {
      ctx.drawImage(video, 0, 0, w, h);
    }
    const clarity = analyzeCanvasClarity(c);
    return { dataUrl: c.toDataURL('image/jpeg', q), clarity };
  }

  async function countdown(sec) {
    for (let i = sec; i > 0; i--) { countEl.textContent = i; await sleep(1000); }
    countEl.textContent = '';
  }

  // ---------- Verify + Punch Execution
  go.addEventListener('click', async () => {
    busy = true; refresh(); result.hidden = true;
    promptEl.textContent = '';

    // Strict client-side check: Block punch if not inside 5m or inaccurate GPS
    if (!geo || !geo.ok || !geo.allowed) {
      const errMsg = geo && geo.error ? geo.error : 'Attendance blocked: You must be physically inside the permitted 5-meter office area to check in.';
      result.className = 'result bad';
      result.textContent = errMsg;
      result.hidden = false;
      busy = false;
      refresh();
      return;
    }
    // Verify server-side GPS accuracy status (tolerance: <= 100m; 5 meters inside accepted)
    if (geo && geo.gps_accurate === false) {
      const errMsg = geo.error || `Attendance blocked: GPS accuracy is too low (±${Math.round(geo.accuracy)}m). Move outdoors or near a window for satellite lock and try again.`;
      result.className = 'result bad';
      result.textContent = errMsg;
      result.hidden = false;
      busy = false;
      refresh();
      return;
    }

    const loc = { lat: geo.lat, lng: geo.lng, accuracy: geo.accuracy };

    try {
      // 1. Ensure live camera video stream is active and awake
      if (video && video.paused) {
        try { await video.play(); } catch(e){}
      }

      // 2. Capture live attendance selfie snapshot with fast face clarity check (no artificial delay)
      promptEl.textContent = 'Step 2/2: Checking face clarity & lighting…';
      let selfieObj = grab(480, 360, 0.80);

      // If camera frame was settling, retry once after 80ms
      if (!selfieObj.clarity.isClear) {
        if (video && video.paused) {
          try { await video.play(); } catch(e){}
        }
        await sleep(80);
        selfieObj = grab(480, 360, 0.80);
      }

      // Face Not Clear / Dark -> POP-UP modal and DO NOT TAKE PUNCH!
      if (!selfieObj.clarity.isClear) {
        showFaceNotClearModal(selfieObj.clarity.reason);
        const err = new Error(selfieObj.clarity.reason);
        err.face_not_clear = true;
        throw err;
      }
      const selfie = selfieObj.dataUrl;

      // 3. Step 1: Android Native BiometricPrompt / WebAuthn Platform Authenticator
      let webauthnAssertion = null;
      let useLiveCameraFallback = !(window.WebAuthnHelper && window.WebAuthnHelper.isSupported());
      if (!useLiveCameraFallback && window.WebAuthnHelper && typeof window.WebAuthnHelper.isPlatformAuthenticatorReady === 'function') {
        try {
          const ready = await window.WebAuthnHelper.isPlatformAuthenticatorReady();
          if (!ready) useLiveCameraFallback = true;
        } catch (e) {
          useLiveCameraFallback = true;
        }
      }

      const isAndroidClient = Boolean(window.AndroidBiometricBridge) || /Android/i.test(navigator.userAgent || '');
      const shouldFallbackToCamera = (err) => {
        const msg = String((err && err.message) || '');
        const name = String((err && err.name) || '');
        if (name === 'NotSupportedError' || name === 'SecurityError' || name === 'UnknownError') return true;
        if (/not supported|no hardware|unavailable|no biometric|setup required|enroll|not ready|no credentials|timed out|timeout/i.test(msg)) return true;
        // On Android, if hardware biometric fails for any non-user-cancel reason, use Live Camera Face ID
        if (isAndroidClient && !/cancel/i.test(msg)) return true;
        return false;
      };

      if (!useLiveCameraFallback) {
        if (!isWebAuthnEnrolled) {
          promptEl.textContent = 'Step 1/2: Binding Phone Biometrics…';
          try {
            await window.WebAuthnHelper.enrollDevice();
            isWebAuthnEnrolled = true;
            checkDeviceStatus();
          } catch (enrollErr) {
            const msg = String(enrollErr && enrollErr.message || '');
            if (shouldFallbackToCamera(enrollErr)) {
              console.warn('Hardware biometrics unavailable, falling back to live camera Face ID:', enrollErr);
              useLiveCameraFallback = true;
            } else {
              console.warn('Auto-enroll cancelled or failed:', enrollErr);
              throw new Error('Phone Biometric setup cancelled: ' + (msg || 'Please tap to bind Biometrics'));
            }
          }
        }

        if (!useLiveCameraFallback) {
          promptEl.textContent = 'Step 1/2: Verify Fingerprint / Face ID…';
          try {
            webauthnAssertion = await window.WebAuthnHelper.getPunchAssertion();
            promptEl.textContent = 'Biometric verified! Recording attendance…';
            if (video && video.paused) {
              try { await video.play(); } catch(e){}
            }
          } catch (authErr) {
            const errMsg = String(authErr && authErr.message || '');
            const errName = String(authErr && authErr.name || '');
            if (/not registered|no credential|not bound|mismatch/i.test(errMsg) || errName === 'InvalidStateError') {
              try {
                promptEl.textContent = 'Registering this phone for your account…';
                await window.WebAuthnHelper.enrollDevice();
                isWebAuthnEnrolled = true;
                checkDeviceStatus();
                webauthnAssertion = await window.WebAuthnHelper.getPunchAssertion();
                promptEl.textContent = 'Biometric verified! Recording attendance…';
              } catch (retryErr) {
                if (video && video.paused) {
                  try { await video.play(); } catch(e){}
                }
                if (shouldFallbackToCamera(retryErr)) {
                  console.warn('Retry biometric unavailable, falling back to live camera Face ID:', retryErr);
                  useLiveCameraFallback = true;
                } else {
                  throw new Error('Biometric verification failed: ' + (retryErr.message || 'Cancelled by user'));
                }
              }
            } else if (shouldFallbackToCamera(authErr)) {
              console.warn('Hardware biometrics unavailable during assertion, falling back to live camera Face ID:', authErr);
              useLiveCameraFallback = true;
            } else {
              console.warn('Biometric assertion failed or cancelled:', authErr);
              if (video && video.paused) {
                try { await video.play(); } catch(e){}
              }
              throw new Error('Biometric verification failed: ' + (errMsg || 'Cancelled by user'));
            }
          }
        }
      }

      let payload;
      if (useLiveCameraFallback) {
        promptEl.textContent = 'Verifying live camera liveness… Please move slightly in front of the camera.';
        if (video && video.paused) {
          try { await video.play(); } catch(e){}
        }
        const chData = await postJSON('/api/challenge', {});
        if (!chData.ok || !chData.token) {
          throw new Error(chData.error || 'Could not start live camera liveness check.');
        }
        const frames = [];
        for (let i = 0; i < 3; i++) {
          const f = grab(320, 240, 0.8);
          if (f && f.dataUrl) frames.push(f.dataUrl);
          if (i < 2) await sleep(260);
        }
        if (frames.length < 3) {
          throw new Error('Could not capture live camera frames. Please ensure camera access is active.');
        }
        promptEl.textContent = 'Liveness captured! Verifying face & attendance…';
        payload = {
          kind,
          selfie,
          token: chData.token,
          frames,
          ...loc
        };
      } else {
        if (!webauthnAssertion) {
          throw new Error('Biometric authentication required: Attendance punching must be verified via phone fingerprint or face unlock. Passwords, PINs, and patterns are strictly disabled.');
        }
        payload = {
          kind,
          selfie,
          webauthn_assertion: webauthnAssertion,
          ...loc
        };
      }

      promptEl.textContent = 'Recording attendance…';
      go.innerHTML = '<span class="spinner-sm" style="display:inline-block;width:15px;height:15px;border:2px solid rgba(255,255,255,0.3);border-top-color:#fff;border-radius:50%;animation:spin 0.6s linear infinite;vertical-align:middle;margin-right:8px"></span> Recording attendance…';
      const res = await postJSON('/api/punch', payload);
      promptEl.textContent = '';

      if (!res.ok) {
        const err = new Error(res.error || 'Something went wrong.');
        err.shield_status = res.shield_status;
        err.face_not_clear = res.face_not_clear;
        if (res.face_not_clear) {
          showFaceNotClearModal(res.error);
        }
        throw err;
      }

      result.className = 'result ok';
      result.hidden = false;
      const durStr = res.duration || res.duration_text || (res.hours !== undefined ? res.hours + ' h' : '');
      const otStr = res.overtime_text || (res.ot_hours ? res.ot_hours + ' h' : '');
      let details = '';

      if (res.auth_method === 'webauthn_face_id' || res.auth_method === 'android_biometric' || res.face_verified) {
        details += `<br><span style="color:#10b981">🛡️ <b>Phone Biometrics Verified</b> (Hardware Cryptographic Signature Valid)</span>`;
      }
      if (durStr) details += `<br>Worked: <strong>${durStr}</strong>`;
      if (otStr && otStr !== '0m' && otStr !== '0 h') details += ` · Overtime: <strong>${otStr}</strong>`;
      if (res.status) details += ` · Status: <strong>${res.status}</strong>`;

      result.innerHTML = `<b>${res.message}</b>` + details;
      go.textContent = '✓ Attendance Marked';
      go.disabled = true;

      // 4. Show dedicated 3D Success Popup Modal containing verified employee details
      const successModal = $('punch-success-modal');
      if (successModal) {
        if ($('punch-modal-emp-name') && res.emp_name) $('punch-modal-emp-name').textContent = res.emp_name;
        if ($('punch-modal-emp-code') && res.emp_code) $('punch-modal-emp-code').textContent = res.emp_code;
        if ($('punch-modal-status-badge')) {
          const stBadge = $('punch-modal-status-badge');
          stBadge.textContent = '✓ ' + (res.punch_status || (kind === 'in' ? 'Checked In' : 'Checked Out'));
          stBadge.className = 'badge b-approved';
        }
        if ($('punch-modal-shift-info')) {
          let sInfo = res.shift || 'Regular Shift';
          if (res.duration) sInfo += ` · Worked ${res.duration}`;
          if (res.ot_hours && res.ot_hours > 0) sInfo += ` (OT: ${res.ot_hours}h)`;
          $('punch-modal-shift-info').textContent = sInfo;
        }
        if ($('punch-modal-date') && res.date) $('punch-modal-date').textContent = res.date;
        if ($('punch-modal-time') && res.time) $('punch-modal-time').textContent = res.time;

        const fallbackEl = $('punch-modal-avatar-fallback');
        if (fallbackEl && res.emp_name) {
          const initials = res.emp_name.split(' ').map(n => n[0]).join('').substring(0, 2).toUpperCase();
          fallbackEl.textContent = initials || '👤';
          fallbackEl.style.display = 'flex';
        }
        const photoEl = $('punch-modal-photo');
        if (photoEl) photoEl.style.display = 'none';

        let secondsRemaining = 5;
        let redirectTimer = null;
        const doRedirect = () => {
          if (redirectTimer) {
            clearInterval(redirectTimer);
            redirectTimer = null;
          }
          location.href = '/dashboard';
        };

        const doneBtn = $('btn-punch-modal-done');
        if (doneBtn) {
          doneBtn.onclick = doRedirect;
          doneBtn.innerHTML = `✓ Done &bull; Return to Dashboard (${secondsRemaining}s)`;
        }
        successModal.style.display = 'flex';

        redirectTimer = setInterval(() => {
          secondsRemaining--;
          if (doneBtn && secondsRemaining > 0) {
            doneBtn.innerHTML = `✓ Done &bull; Return to Dashboard (${secondsRemaining}s)`;
          } else if (secondsRemaining <= 0) {
            doRedirect();
          }
        }, 1000);
      } else {
        setTimeout(() => location.href = '/dashboard', 2200);
      }
      return;

    } catch (e) {
      promptEl.textContent = '';
      countEl.textContent = '';
      const lowerErr = (e.message || '').toLowerCase();
      if (e.face_not_clear || lowerErr.includes('face not clear') || lowerErr.includes('black or too dark') || lowerErr.includes('blurry') || lowerErr.includes('brighter place') || lowerErr.includes('shadow') || lowerErr.includes('backlit') || lowerErr.includes('lighting') || lowerErr.includes('covered') || lowerErr.includes('closed')) {
        showFaceNotClearModal(e.message);
      }
      result.className = 'result bad';
      result.hidden = false;
      if (e.shield_status === 'BLOCKED' || (e.message && (e.message.includes('Blocked') || e.message.includes('locked')))) {
        result.innerHTML = `🚨 <b>AI Biometric Defense:</b> ${e.message}<br><small style="margin-top:6px;display:block;opacity:0.9">Your employee ID has been locked for security. Please contact HR Administration to review the biometric audit log and unlock your ID.</small>`;
        go.disabled = true;
        go.textContent = '🔒 Account Locked by AI';
        return;
      }
      result.textContent = e.message;
      // Only refresh GPS if GPS fix was missing/invalid or error is GPS-related, preventing stuck 'Acquiring GPS' loading
      if (!geo || !geo.ok || (e.message && e.message.toLowerCase().includes('gps'))) {
        locate();
      }
    }

    busy = false;
    refresh();
  });

  // Quick Bind Phone Biometrics Button
  const quickBindBtn = $('btn-quick-bind-faceid');
  const quickBindStatus = $('quick-bind-status');
  if (quickBindBtn) {
    quickBindBtn.addEventListener('click', async () => {
      quickBindBtn.disabled = true;
      quickBindBtn.textContent = 'Authenticating Phone Biometrics…';
      if (quickBindStatus) {
        quickBindStatus.style.display = 'block';
        quickBindStatus.style.color = 'var(--text-muted)';
        quickBindStatus.textContent = 'Please confirm with Fingerprint or Face ID on your phone…';
      }
      try {
        const res = await window.WebAuthnHelper.enrollDevice();
        isWebAuthnEnrolled = true;
        if (quickBindStatus) {
          quickBindStatus.style.color = '#10b981';
          quickBindStatus.innerHTML = '<b>✓ ' + res.message + ' You can now tap Verify &amp; Check In below.</b>';
        }
        quickBindBtn.style.display = 'none';
        checkDeviceStatus();
      } catch (err) {
        quickBindBtn.disabled = false;
        quickBindBtn.textContent = '📱 Retry Binding Phone Biometrics';
        if (quickBindStatus) {
          quickBindStatus.style.color = '#ef4444';
          quickBindStatus.textContent = 'Setup failed: ' + (err.message || 'Cancelled');
        }
      }
    });
  }

  locate();
  startCamera();
  checkDeviceStatus();
})();
