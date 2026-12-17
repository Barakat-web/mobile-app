# ShopManager Mobile (Flet + GitHub Actions)

## طريقة بناء الـ APK مجاناً بدون تحميل Android SDK:
1. ارفع جميع الملفات دي على Repo جديد في GitHub.
2. (اختياري لإنشاء ملفات PDF بالعربي) ضع ملف خط عربي مثل `Cairo-Regular.ttf` داخل مجلد `src/assets/`.
3. ادخل على تبويب **Actions** في GitHub واضغط على **Build Flet Android APK** ثم **Run workflow**.
4. بعد انتهاء البناء (حوالي 8-12 دقيقة)، انزل إلى قسم **Artifacts** وحمل `shop-manager-apk`.
5. فك الضغط وثبت ملف `.apk` على موبايلك.
