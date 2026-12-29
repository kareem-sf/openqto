<div dir="rtl">

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/svg/logo_horizontal_color_dark.svg">
    <img alt="OpenQTO" src="assets/brand/svg/logo_horizontal_color.svg" width="280">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/kareem-sf/openqto/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://github.com/kareem-sf/openqto/releases/latest"><img alt="Release v0.0.7" src="assets/brand/svg/badge_release.svg"></a>
  <a href="LICENSE"><img alt="License" src="assets/brand/svg/badge_license.svg"></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>العربية</strong> · <a href="https://kareemsafwat.com/openqto"><strong>kareemsafwat.com/openqto</strong></a>
</p>

> **نماذج الذكاء الاصطناعي العادية بتخمّن كميات اللوحات. OpenQTO بيقيس هندسة ملفات `DWG` و`DXF` و`PDF` و`IFC` بدقة حتمية 100% داخل ChatGPT أو Claude أو Gemini أو Cursor أو Antigravity أوفلاين بالكامل.**

<!-- DEMO_SLOT: replace with zero-CLI ChatGPT/Claude prompt v0.0.5 demo GIF when ready -->
<p align="center">
  <a href="https://kareemsafwat.com/openqto">
    <img src="assets/demo/openqto_v005_preview.png" alt="OpenQTO v0.0.5 معاينة إثبات بصري لحصر لوحات الـ PDF وشيت الإكسيل بالمعادلات الحية" width="100%">
  </a>
</p>

### ابدأ ببرومبت واحد (مع أي وكيل ذكاء اصطناعي)

انسخ هذا السطر الواحد داخل **ChatGPT أو Claude أو Gemini أو Cursor أو Antigravity** وسيقوم الوكيل بالتجهيز وقراءة المهارة تلقائياً:

<div dir="ltr">

```text
Set up OpenQTO from https://github.com/kareem-sf/openqto and read its skill.
```

</div>

يقرأ الوكيل ملف [`llms.txt`](llms.txt) و[`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) ويجهّز الأداة تلقائياً ثم يستقبل أول لوحة `.dwg` أو `.dxf` أو `.pdf` أو `.ifc` فوراً. العرض التفاعلي والإثباتات البصرية: [**kareemsafwat.com/openqto**](https://kareemsafwat.com/openqto).

### أبرز القدرات (صفر تخمين هندسي)

- **تسريع لوحات PDF الكثيفة وحصر كهرباء الإنارة PDF وفحص لوحات التوزيع (`v0.0.7`):** يسرّع معالجة لوحات الأوتوكاد PDF الثقيلة بتطابق كميات `0.000%` (أسرع بنسبة `70.33%` على لوحة `1.50` مليون مسار) ويضيف النزولات الرأسية الموثّقة على لوحات إنارة PDF، وملخصات إكسيل منفصلة لأنظمة العادي والطوارئ والبطارية المركزية (`Normal` / `Emergency` / `CBS`) بمعادلات `=SUMIFS` حية، ومطابقة تلقائية ثنائية الاتجاه بين اللوحة وجدول لوحة التوزيع مع `5` طبقات إثبات بصرية ملوّنة (للمسارات الأفقية المرسومة فقط مع تنبيه الـ Homerun بصفر متر مضاف).
- **حصر الكهرباء 2D: النزولات الرأسية، الصواعد، وفرد الأسلاك من جدول اللوحات (`v0.0.6`):** ارفع لوحة الكهرباء `DWG`/`DXF` مع ملف القطاع وجدول لوحة التوزيع (`ACAD_TABLE` أو PDF)، ويحسب النزولات الرأسية للأجهزة والصواعد من فروق مناسيب القطاع وفرد الأسلاك المفردة والأرضي منفصلاً، مع تثبيت معامل `1x` للكابلات متعددة القلوب وخانات زرقاء قابلة للتعديل المباشر في الإكسيل، وحجر أي توصيف كابل مبهم وحظر مخططات الـ SLD بدون مقياس.
- **حصر لوحات الـ PDF مباشرةً (`v0.0.5`):** يحصر لوحات الأوتوكاد المحوّلة لـ PDF بالطبقات، واللوحات المسطّحة بدون طبقات، والملفات متعددة الصفحات، واللوحات المسحوبة سكانر المائلة والمختومة، مع حظر تلقائي لفخ تصغير الطباعة (`94.5%` Fit-to-Page) وانحراف المقياس فوق `5%` (`0.0%` هلوسة صامتة عبر 48 لوحة اختبار).
- **أوتوكاد وبيم ثلاثي الأبعاد أوفلاين (`DWG` / `DXF` / `IFC`):** يقرأ ملفات `.dwg` (`R14` حتى `2026`) و`.dxf` ونماذج الريفيت `IFC` محلياً داخل شات الذكاء الاصطناعي بدون رفع أي لوحة لسيرفرات خارجية، مع خصم الفتحات تلقائياً (`POMI` / `NRM2` / `CESMM4`).
- **شيت إكسيل جاهز للمراجعة + إثباتات بصرية (`QTO_Package.zip`):** يخرج شيتات نظيفة متعددة التبويبات بمعادلات حية (`=ROUND` و`=SUBTOTAL` و`=SUMIFS` بصفر أخطاء معادلات)، وروابط صور إثبات لكل بند، وسجل تحقق مدمج ضد التلاعب.

<details>
<summary>بديل محادثات المتصفح الأوفلاين (إذا كان ChatGPT Web أو Claude Web أو Gemini Web يمنع الوصول لـ GitHub)</summary>

إذا كانت مساحة عمل المتصفح بلا وصول خارجي إلى GitHub، اتبع هاتين الخطوتين للعمل أوفلاين:

1. احصل على أحدث حزمة مهارة أوفلاين من [**صفحة إصدارات OpenQTO**](https://github.com/kareem-sf/openqto/releases/latest) (دون فك ضغطها).
2. اسحبها مباشرةً داخل الشات (أو ارفعها مرة واحدة في تبويب **Skills** أو ملفات الـ **Project**) مع لوحة `.dwg` أو `.dxf` أو `.pdf` أو `.ifc` واكتب:
   ```text
   احصرلي اللوحة دي
   ```

</details>

<details>
<summary>للمطورين ومستخدمي سطر الأوامر (Cursor, Antigravity, Claude Code, Codex, Python)</summary>

**التجهيز المحلي ببرومبت واحد:**

<div dir="ltr">

```text
Set up OpenQTO from https://github.com/kareem-sf/openqto and read its skill.
```

</div>

التثبيت المحلي يشمل حساب المجسمات ثلاثية الأبعاد (`ifcopenshell`) وتحويل `.dwg` المحلي (`pycadkit` / ODA) وحصر لوحات السكانر الكامل بالرؤية الحاسوبية والـ OCR وقفل معايرة المقياس.

- **الفهرس الآلي ووثائق المهارة:** [`llms.txt`](llms.txt) و[`skills/openqto/SKILL.md`](skills/openqto/SKILL.md) و[`skills/openqto/references/mapping_and_sheetspec.md`](skills/openqto/references/mapping_and_sheetspec.md)
- **التثبيت المباشر بـ Python:**
  - النسخة الكاملة (CAD + PDF/CV/OCR + 3D BIM): `python -m pip install "openqto[all] @ git+https://github.com/kareem-sf/openqto.git"`
  - نسخة CAD + PDF/CV: `python -m pip install "openqto[pdf] @ git+https://github.com/kareem-sf/openqto.git"`
  - النسخة الأساسية (CAD + PDF فيكتور + IFC خفيف): `python -m pip install "git+https://github.com/kareem-sf/openqto.git"`
- **فحص أو تثبيت التحديثات من GitHub:** `openqto update` (أو `openqto update --check` للفحص فقط، و`OPENQTO_NO_UPDATE_CHECK=1` لإيقاف الفحص الأسبوعي التلقائي)، أو اكتب ببساطة `حدّث OpenQTO لآخر نسخة`.
- **تفعيل أو فحص الترخيص التجاري الأوفلاين:** `openqto license activate openqto-license.json` و`openqto license status` و`openqto license inspect <file>`
- **بناء حزمة المهارات الأوفلاين محلياً:** `python scripts/build_skill_zip.py` (مع `--license path/to/openqto-license.json` لإنتاج حزمة تجارية مفعّلة مسبقاً)

</details>

---

## جدول التوافق مع المنصات والملفات

| المنصة | ملاحظات التجهيز والباقات | ملفات `.dxf` / `.dwg` | ملفات `.pdf` (فيكتور، هجين، سكانر) | ملفات `.ifc` (Revit / BIM) |
|---|---|---|---|---|
| **Claude** (ويب وديسكتوب) | تجهيز ببرومبت واحد *(يعمل بالكامل على **الباقة المجانية Free** وPro وMax وTeam)* | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` *(يفضل تفعيل `Export base quantities` في Revit)* |
| **ChatGPT** (ويب وديسكتوب) | تجهيز ببرومبت واحد *(يُفضّل **Plus / Pro / Team**؛ الباقة المجانية قد تصل لحد تحليل البيانات اليومي)* | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` |
| **Gemini** (ويب وتطبيقات) | تجهيز ببرومبت واحد *(ويب وديسكتوب وEnterprise)* | شغال 100% أوفلاين + تحويل `.dwg` تلقائي مدمج | حصر فيكتور بالطبقات ومسطّح ومتعدد الصفحات وسكانر أوفلاين | قارئ مدمج للأعداد والأبعاد و`Qto_*` |
| **Cursor / Antigravity / Claude Code / Gemini CLI** | تثبيت محلي ببرومبت واحد *(الحزمة الكاملة أوفلاين)* | تحويل `.dwg` / `.dxf` محلي + تدقيق فقد العناصر | محرك فيكتور ومسطّح وهجين وسكانر كامل بالرؤية والـ OCR | حجوم ثلاثية الأبعاد كاملة (`ifcopenshell`) + `Qto_*` |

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
- **داخل وكيل الذكاء الاصطناعي:** اكتب `حدّث OpenQTO لآخر نسخة` (أو راجع [أحدث إصدار](https://github.com/kareem-sf/openqto/releases/latest) إذا كنت تعمل داخل مساحة متصفح أوفلاين).

## الرخصة والاستخدام التجاري

طوّرتُ **OpenQTO** (`v0.0.2+`) كمحرك **متاح المصدر (Source-Available)** برخصة مزدوجة:

- **مجاني للأفراد والطلاب والمهندس المستقل (Solo Freelancer):** مرخّص برخصة [**PolyForm Noncommercial License 1.0.0**](LICENSE) مع إعفاء إضافي صريح في [**COMMERCIAL.ar.md**](COMMERCIAL.ar.md) يسمح لـ **المهندس المستقل (شخص واحد يعمل لحسابه الخاص)** بالاستخدام المجاني، ويمنح المكاتب والشركات **فترة تجربة مجانية 14 يوماً**.
- **رخصة تجارية مدفوعة للمكاتب والشركات (شخصان فأكثر):** أي مكتب هندسي، مكتب استشاري، شركة مقاولات، أو كيان يعمل به **2+ أشخاص** (بما في ذلك استخدام موظف للأداة في شغل الشركة بعد فترة الـ 14 يوماً) يتطلب **رخصة تجارية سنوية** (تشمل **حق استخدام دائم Perpetual Fallback**، مفتاح ترخيص أوفلاين يزيل العلامة المائية في الإكسيل وختم صور الإثبات تماماً ويثبّت اسم شركتك في تذييل الطباعة وبيانات الملكية المدمجة، شهادة ترخيص وفاتورة، ودعم فني مباشر).
- **الباقات وطلب عرض سعر (Quote):** راجع [**COMMERCIAL.ar.md**](COMMERCIAL.ar.md) ([English](COMMERCIAL.md)) لتفاصيل باقات **Small Office (≤5)** و**Company (≤20)** و**Enterprise (20+)** (مع تسعير محلي مخصص لمصر عبر InstaPay أو تحويل بنكي)، أو راسلني على [**kareem@kareemsafwat.com**](mailto:kareem@kareemsafwat.com) أو عبر [kareemsafwat.com/openqto](https://kareemsafwat.com/openqto).

راجع [NOTICE](NOTICE) و[TRADEMARKS.md](TRADEMARKS.md) لتفاصيل حقوق المكتبات والعلامة التجارية.

</div>
