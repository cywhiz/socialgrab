# SocialGrab — Android Expo App

Official Android mobile application for **SocialGrab**, built with **React Native** and **TypeScript**.

---

## ⚡ React Native vs TypeScript: Which is better?

They are **not competitors**; they work together:
* **React Native** is the **runtime framework** that compiles to native Android UI components (Views, Text, Image, Native Media Player) powered by the Meta Hermes JavaScript engine.
* **TypeScript** is the **programming language**. It gives compile-time type safety, autocompletes API responses, and prevents runtime bugs.
* **Best & Most Optimized Practice**: **React Native WITH TypeScript** is the gold standard. During compilation, TypeScript types are completely stripped, resulting in identical bundle size and zero runtime overhead compared to plain JavaScript.

---

## 🚀 Running the App Locally

### 1. Start the FastAPI backend
From the root directory:
```bash
uv run main.py
```
* On an **Android Emulator**: The app connects automatically to `http://10.0.2.2:8000` (Android's alias for host PC localhost).
* On a **Physical Phone**: Tap the ⚙️ Settings icon in the app header and set your PC's local Wi-Fi IP (e.g., `http://192.168.1.10:8000`).

### 2. Start the Expo Dev Server
From the `mobile/` directory:
```bash
npx expo start
```
* Press `a` to open in Android Emulator, or scan the QR code using the **Expo Go** app on your phone.

---

## 📦 How to Build the Standalone Android APK

Expo uses **EAS Build** (Expo Application Services). In [mobile/eas.json](file:///d:/projects/socialgrab/mobile/eas.json), `buildType: "apk"` is already pre-configured to output an installable `.apk` instead of Google Play `.aab`.

### Option A: Free Cloud Build (Recommended — No Android Studio or Java setup required)

1. **Install EAS CLI and log in**:
   ```bash
   npm install -g eas-cli
   npx eas login
   ```
   *(Create a free account at [expo.dev](https://expo.dev) if you don't have one)*

2. **Configure project ID**:
   ```bash
   npx eas project:init
   ```

3. **Trigger the APK build**:
   ```bash
   npx eas build -p android --profile preview
   ```
   * EAS will build the `.apk` on Expo's high-speed cloud build farm.
   * When complete (usually 3–5 minutes), it gives you a direct link and QR code to download and install the `.apk` on any Android device.

---

### Option B: Local Machine Build (Offline with Android Studio / NDK)

If you have Android Studio, Android SDK, and JDK 17 installed:
```bash
npx eas build -p android --profile preview --local
```
This generates the `.apk` directly inside your `mobile/` directory.

---

### Option C: Standalone Native Android Project (Prebuild)

If you prefer building directly with Gradle:
```bash
npx expo prebuild --platform android
cd android
./gradlew assembleRelease
```
The output APK will be generated at:
`android/app/build/outputs/apk/release/app-release.apk`
