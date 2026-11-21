importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js");
importScripts("https://www.gstatic.com/firebasejs/10.12.2/firebase-messaging-compat.js");
importScripts("/firebase-config.js");
if (self.FIREBASE_CONFIG && !String(self.FIREBASE_CONFIG.apiKey).startsWith("REPLACE")) {
  firebase.initializeApp(self.FIREBASE_CONFIG);
  firebase.messaging(); // notification payloads from FCM are displayed automatically in the background
}
