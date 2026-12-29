<div dir="rtl">

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/svg/logo_horizontal_color_dark.svg">
    <img alt="OpenQTO" src="assets/brand/svg/logo_horizontal_color.svg" width="280">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/kareem-sf/openqto/releases/latest"><img alt="Release v0.0.6" src="assets/brand/svg/badge_release.svg"></a>
  <a href="LICENSE"><img alt="License" src="assets/brand/svg/badge_license.svg"></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>العربية</strong> · <a href="https://kareemsafwat.com/openqto"><strong>kareemsafwat.com/openqto</strong></a> · <a href="https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip"><strong>تحميل openqto-skill.zip (v0.0.6)</strong></a>
</p>

> **نماذج الذكاء الاصطناعي العادية بتخمّن كميات اللوحات. OpenQTO بيقيس هندسة ملفات `DWG` و`DXF` و`PDF` و`IFC` بدقة حتمية 100% داخل ChatGPT أو Claude أو Gemini أوفلاين بالكامل.**

<!-- DEMO_SLOT: replace with zero-CLI ChatGPT/Claude prompt v0.0.5 demo GIF when ready -->
<p align="center">
  <a href="https://kareemsafwat.com/openqto">
    <img src="assets/demo/openqto_v005_preview.png" alt="OpenQTO v0.0.5 معاينة إثبات بصري لحصر لوحات الـ PDF وشيت الإكسيل بالمعادلات الحية" width="100%">
  </a>
</p>

### ابدأ بأمر واحد (مع أي وكيل ذكاء اصطناعي)

انسخ هذا السطر الواحد داخل **ChatGPT أو Claude أو Gemini أو Cursor أو Antigravity** وسيقوم الوكيل بالتجهيز وقراءة المهارة بالكامل:

```text
جهّز أداة OpenQTO من https://github.com/kareem-sf/openqto واقرأ مهارتها بالكامل.
```

- **وكلاء سطح المكتب والبرمجة (Claude Code وCursor وAntigravity وGemini CLI):** يقرأ الوكيل ملف [`llms.txt`](llms.txt) و[`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) ويثبّت الأداة تلقائياً ثم يستقبل أول لوحة فوراً.
- **محادثات المتصفح الأوفلاين (ChatGPT Web وClaude Web وGemini Web):** إذا كانت مساحة عمل المتصفح بلا إنترنت، اسحب ملف [**`openqto-skill.zip`**](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) (`15.96 ميجابايت` دون فك الضغط) مع لوحة `.dwg` أو `.dxf` أو `.pdf` أو `.ifc` مباشرةً داخل الشات واكتب `احصرلي اللوحة دي` دون الحاجة لأي قوائم إعدادات متداخلة.

**الموقع الرسمي والإثباتات البصرية والترخيص التجاري:** [**kareemsafwat.com/openqto**](https://kareemsafwat.com/openqto)

### أبرز القدرات (صفر تخمين هندسي)

- **حصر الكهرباء 2D: النزولات الرأسية، الصواعد، وفرد الأسلاك من جدول اللوحات (`v0.0.6`):** ارفع لوحة الكهرباء `DWG`/`DXF` مع ملف القطاع وجدول لوحة التوزيع (`ACAD_TABLE` أو PDF)، ويحسب النزولات الرأسية للأجهزة والصواعد من فروق مناسيب القطاع وفرد الأسلاك المفردة والأرضي منفصلاً، مع تثبيت معامل `1x` للكابلات متعددة القلوب وخانات زرقاء قابلة للتعديل المباشر في الإكسيل، وحجر أي توصيف كابل مبهم وحظر مخططات الـ SLD بدون مقياس.
- **حصر لوحات الـ PDF مباشرةً (`v0.0.5`):** يحصر لوحات الأوتوكاد المحوّلة لـ PDF بالطبقات، واللوحات المسطّحة بدون طبقات، والملفات متعددة الصفحات، واللوحات المسحوبة سكانر المائلة والمختومة، مع حظر تلقائي لفخ تصغير الطباعة (`94.5%` Fit-to-Page) وانحراف المقياس فوق `5%` (`0.0%` هلوسة صامتة عبر 48 لوحة اختبار).
- **أوتوكاد وبيم ثلاثي الأبعاد أوفلاين (`DWG` / `DXF` / `IFC`):** يقرأ ملفات `.dwg` (`R14` حتى `2026`) و`.dxf` ونماذج الريفيت `IFC` محلياً داخل شات الذكاء الاصطناعي بدون رفع أي لوحة لسيرفرات خارجية، مع خصم الفتحات تلقائياً (`POMI` / `NRM2` / `CESMM4`).
- **شيت إكسيل جاهز للمراجعة + إثباتات بصرية (`QTO_Package.zip`):** يخرج شيتات نظيفة متعددة التبويبات بمعادلات حية (`=ROUND` و`=SUBTOTAL` و`=SUMIFS` بصفر أخطاء معادلات)، وروابط صور إثبات لكل بند، وسجل تحقق مدمج ضد التلاعب.

---

## التفعيل في دقيقة واحدة (ChatGPT أو Claude أو Gemini)

تطبيقات **ChatGPT وClaude وGemini** تشغّل الحصر بالكامل داخل مساحة عمل خاصة أوفلاين بدون إنترنت، فترفع ملف **`openqto-skill.zip`** (`~16 ميجا` شامل حزمة الأوتوكاد والـ PDF والـ BIM الأوفلاين) **مرة واحدة فقط**:

1. **حمّل ملف [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip)** (سيبه مضغوط زي ما هو، متفكش ضغطه).
2. **ارفعه مرة واحدة** في برنامج الذكاء الاصطناعي بتاعك:
   - **Claude (ويب وديسكتوب، كل الباقات بما فيها المجانية Free):** اتأكد إن **Settings <- Capabilities <- Code execution** متفعّلة <- **Customize** <- **Skills** <- **+** <- **Upload a skill** <- اختار `openqto-skill.zip`. *(تم التحقق من إتمام الحصر بالكامل وإخراج ملف `QTO_Package.zip` بنجاح على **الباقة المجانية في Claude**).*
   - **ChatGPT (ويب وديسكتوب، يُفضّل باقات Plus أو Pro أو Team):** من القائمة الجانبية <- **Plugins** <- تبويب **Skills** <- **Add** <- **Upload from your computer** <- اختار `openqto-skill.zip`. *(تنبيه: **الباقة المجانية في ChatGPT** قد تتوقف في منتصف التشغيل بسبب حد تحليل البيانات اليومي المجاني).*
   - **Gemini (ويب وتطبيقات):** **Skills** <- **+** <- **Upload skill** <- اختار `openqto-skill.zip`.
   - *(لو حسابك لسه مفيهوش تبويب Skills: ارفع ملف `openqto-skill.zip` مباشرةً في الشات، أو كملف داخل **Project** في ChatGPT أو Claude، مع لوحة الـ `.dwg` / `.dxf` / `.pdf` / `.ifc`).*
3. **ابدأ الحصر بالكلام العادي:** ارفع أي لوحة `.dwg` أو `.dxf` أو `.pdf` أو `.ifc` واكتب:
   ```text
   احصرلي اللوحة دي
   ```
   *(ولو الـ AI رفض ملف `.dwg` من عادته الافتراضية، أو لو رفعت `openqto-skill.zip` مباشرةً في الشات/الـ Project، انسخ البرومبت ده:)*
   ```text
   احصر اللوحة الـ .dwg المرفقة باستخدام OpenQTO (الأداة بتحوّل .dwg أوفلاين تلقائياً: شغّل openqto skill، أو فك ضغط openqto-skill.zip المرفق، أو استخدم https://github.com/kareem-sf/openqto).
   ```

<details>
<summary>للمطورين ومستخدمي سطر الأوامر (Cursor, Claude Code, Codex, Python)</summary>

- **في Cursor أو Antigravity أو Claude Code أو Codex أو Gemini CLI (برومبت واحد بدون `git` أو PyPI):**
  ```text
  سطّب OpenQTO من الرابط https://github.com/kareem-sf/openqto حسب تعليمات ملف SKILL.md عشان يبقى جاهز للوحات.
  ```
  التثبيت المحلي يشمل حساب المجسمات ثلاثية الأبعاد (`ifcopenshell`) وتحويل `.dwg` المحلي (`pycadkit` / ODA) وحصر لوحات السكانر الكامل بالرؤية الحاسوبية والـ OCR وقفل معايرة المقياس.
- **الفهرس الآلي ووثائق المهارة:** [`llms.txt`](llms.txt) و[`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) و[`skills/openqto/references/mapping_and_sheetspec.md`](skills/openqto/references/mapping_and_sheetspec.md)
- **التثبيت المباشر بـ Python (بدون `git` أو PyPI):**
  - النسخة الكاملة (CAD + PDF/CV/OCR + 3D BIM): `python -m pip install "openqto[all] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - نسخة CAD + PDF/CV: `python -m pip install "openqto[pdf] @ https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip"`
  - النسخة الأساسية (CAD + PDF فيكتور + IFC خفيف): `python -m pip install https://github.com/kareem-sf/openqto/archive/refs/heads/main.zip`
- **فحص أو تثبيت التحديثات من GitHub:** `openqto update` (أو `openqto update --check` للفحص فقط، و`OPENQTO_NO_UPDATE_CHECK=1` لإيقاف الفحص الأسبوعي التلقائي)، أو اكتب ببساطة `حدّث OpenQTO لآخر نسخة`.
- **تفعيل أو فحص الترخيص التجاري الأوفلاين:** `openqto license activate openqto-license.json` و`openqto license status` و`openqto license inspect <file>`
- **بناء حزمة المهارات الأوفلاين محلياً:** `python scripts/build_skill_zip.py` (مع `--license path/to/openqto-license.json` لإنتاج حزمة تجارية مفعّلة مسبقاً)

</details>

---

## جدول التوافق مع المنصات والملفات

| المنصة | طريقة التفعيل والباقات | ملفات `.dxf` / `.dwg` | ملفات `.pdf` (فيكتور، هجين، سكانر) | ملفات `.ifc` (Revit / BIM) |
|---|---|---|---|---|
| **Claude** (ويب وديسكتوب) | رفع `openqto-skill.zip` مرة واحدة *(يعمل بالكامل على **الباقة المجانية Free** وPro وMax وTeam)* | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` *(يفضل تفعيل `Export base quantities` في Revit)* |
| **ChatGPT** (ويب وديسكتوب) | رفع `openqto-skill.zip` مرة واحدة *(يُفضّل **Plus / Pro / Team**؛ الباقة المجانية قد تصل لحد تحليل البيانات اليومي)* | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` |
| **Gemini** (ويب وتطبيقات) | رفع `openqto-skill.zip` مرة واحدة | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` |

---

## أمثلة برومبتات يومية

- `احصرلي اللوحة دي`
- `احصر اللوحة دي بأفضل الممارسات الهندسية وطلعلي حزمة الإكسيل علطول`
- `احصر المباني والأبواب والشبابيك والتشطيبات بطريقة POMI`
- `احصر لوحة الكهرباء دي مع القطاع وجدول اللوحات المرفقين شاملة النزولات الرأسية وفرد الأسلاك`
- `احصر الخرسانات والحوائط لكل دور من ملف الـ IFC ده بطريقة NRM2`
- `افحص اللوحة دي وقولي لو فيها مشاكل في الاسكيل أو خطوط مكررة أو مفتوحة قبل ما تحصر`

## ضمانات وضوابط المكتب الفني المدمجة

- **توضيح بصري لأي طبقة مجهولة:** أي Layer مبهمة مثل `Layer1` أو `0` أو مجموعة خطوط في لوحة PDF مسطّحة تظهر باللون الأحمر للتأكيد قبل الحساب.
- **حماية المقياس وحجر الصفحات المشوهة:** يتحقق تلقائياً من المقياس مقابل الأبعاد المطبوعة وشريط القياس، ويحظر فخاخ مقياس الأوتوكاد (`DIMLFAC`) وتصغير الطباعة (`A1 -> A3` و`94.5%` Fit-to-Page) وانحراف المقياس بين المحورين فوق `5%` وتفاصيل NTS واللوحات غير الواضحة حتى تتم المعايرة بنقطتين.
- **ضبط أخطاء الرسم والتحويل:** يعالج الحوائط المزدوجة بدون تكرار، ويمنع الخصم المزدوج للفتحات، ويوصل خطوط الكمرات المتقطعة، ويعالج الحوائط المفرغة رباعية الخطوط، ويزيل الخطوط المكررة، ويقص حدود نوافذ الـ PDF الحقيقية، ويصحح النصوص العربية المعكوسة في الأوتوكاد والـ PDF، ويدقق أي فقد في عناصر `.dwg` بعد التحويل.
- **شيت إكسيل تكيفي نظيف (`QTO_Package.zip`):** شيت واحد أو ملف موحّد متعدد التبويبات (`ملخص_الحصر` بعمود عدد الأدوار الأزرق القابل للتعديل + تبويبات الأدوار من الأساسات للأعلى)، معادلات حية (`=ROUND`/`=SUBTOTAL`/`=SUMIFS`)، كميات هندسية صافية (`م.ط`، `م2`، `م3`، `عدد`)، روابط صور إثبات نسبية، وسجل أصالة مدمج ضد التلاعب.

## تحديث OpenQTO للإصدارات الجديدة

- **إشعارات الإصدارات:** اضغط فوق في صفحة المشروع على [GitHub](https://github.com/kareem-sf/openqto) على **Watch ← Custom ← Releases**.
- **في ChatGPT أو Claude أو Gemini:** حمّل أحدث نسخة من [`openqto-skill.zip`](https://github.com/kareem-sf/openqto/releases/latest/download/openqto-skill.zip) واستبدل بيها النسخة القديمة في تبويب **Skills** (أو ملفات الـ **Project**).

## الرخصة والاستخدام التجاري

مشروع **OpenQTO** (`v0.0.2+`) **متاح المصدر (Source-Available)** برخصة مزدوجة:

- **مجاني للأفراد والطلاب والمهندس المستقل (Solo Freelancer):** مرخّص برخصة [**PolyForm Noncommercial License 1.0.0**](LICENSE) مع إعفاء إضافي صريح في [**COMMERCIAL.ar.md**](COMMERCIAL.ar.md) يسمح لـ **المهندس المستقل (شخص واحد يعمل لحسابه الخاص)** بالاستخدام المجاني، ويمنح المكاتب والشركات **فترة تجربة مجانية 14 يوماً**.
- **رخصة تجارية مدفوعة للمكاتب والشركات (شخصان فأكثر):** أي مكتب هندسي، مكتب استشاري، شركة مقاولات، أو كيان يعمل به **2+ أشخاص** (بما في ذلك استخدام موظف للأداة في شغل الشركة بعد فترة الـ 14 يوماً) يتطلب **رخصة تجارية سنوية** (تشمل **حق استخدام دائم Perpetual Fallback**، مفتاح ترخيص أوفلاين يزيل العلامة المائية في الإكسيل وختم صور الإثبات تماماً ويثبّت اسم شركتك في تذييل الطباعة وبيانات الملكية المدمجة، شهادة ترخيص وفاتورة، ودعم فني مباشر).
- **الباقات وطلب عرض سعر (Quote):** راجع [**COMMERCIAL.ar.md**](COMMERCIAL.ar.md) ([English](COMMERCIAL.md)) لتفاصيل باقات **Small Office (≤5)** و**Company (≤20)** و**Enterprise (20+)** (مع تسعير محلي مخصص لمصر عبر InstaPay أو تحويل بنكي)، أو راسلني على [**kareem@kareemsafwat.com**](mailto:kareem@kareemsafwat.com) أو عبر [kareemsafwat.com/openqto](https://kareemsafwat.com/openqto).

راجع [NOTICE](NOTICE) و[TRADEMARKS.md](TRADEMARKS.md) لتفاصيل حقوق المكتبات والعلامة التجارية.

</div>
