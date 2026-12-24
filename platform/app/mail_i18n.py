"""Email templates in other languages (8.4.7). Draft translations: a native speaker should review them; an administrator's own
template (System settings > Email) always wins. Placeholders ({{...}}) are the same as the English templates."""
T = {
    "fr": {
        "alert": ("[{{severity}}] {{title}}", "{{title}}\n\nGravité : {{severity}}\nSignalé : {{raised_at}}\n\n{{details}}\n\nOuvrir : {{link}}\n\n{{product}}"),
        "report": ("{{report}} ({{generated_at}})", "Votre rapport programmé « {{report}} » est joint ({{rows}} lignes).\n\nPériode : {{period}}\nGénéré : {{generated_at}}\n\n{{product}}"),
        "password_reset": ("Réinitialisez votre mot de passe {{product}}", "Bonjour {{name}},\n\nQuelqu'un a demandé à réinitialiser le mot de passe de {{username}}. Si c'était vous, ouvrez ce lien dans les {{expires_minutes}} minutes :\n\n{{link}}\n\nSinon, ignorez cet e-mail : votre mot de passe ne change pas.\n\n{{product}}"),
        "missed_call": ("Appel manqué de {{caller}}", "Bonjour {{name}},\n\nVous avez manqué un appel sur le poste {{extension}}.\n\nDe : {{caller}}\nQuand : {{missed_at}}\nPourquoi : {{reason}}\n\n{{product}}"),
    },
    "ar": {
        "alert": ("[{{severity}}] {{title}}", "{{title}}\n\nالخطورة: {{severity}}\nوقت التنبيه: {{raised_at}}\n\n{{details}}\n\nافتح: {{link}}\n\n{{product}}"),
        "report": ("{{report}} ({{generated_at}})", "تقريرك المجدول \"{{report}}\" مرفق ({{rows}} صفًا).\n\nالفترة: {{period}}\nتاريخ الإنشاء: {{generated_at}}\n\n{{product}}"),
        "password_reset": ("أعد تعيين كلمة مرور {{product}}", "مرحبًا {{name}}،\n\nطلب أحدهم إعادة تعيين كلمة مرور {{username}}. إذا كنت أنت، افتح هذا الرابط خلال {{expires_minutes}} دقيقة:\n\n{{link}}\n\nإذا لم تكن أنت، تجاهل هذه الرسالة: كلمة مرورك لن تتغير.\n\n{{product}}"),
        "missed_call": ("مكالمة فائتة من {{caller}}", "مرحبًا {{name}}،\n\nفاتتك مكالمة على التحويلة {{extension}}.\n\nمن: {{caller}}\nالوقت: {{missed_at}}\nالسبب: {{reason}}\n\n{{product}}"),
    },
    "sw": {
        "alert": ("[{{severity}}] {{title}}", "{{title}}\n\nUzito: {{severity}}\nImetolewa: {{raised_at}}\n\n{{details}}\n\nFungua: {{link}}\n\n{{product}}"),
        "report": ("{{report}} ({{generated_at}})", "Ripoti yako iliyopangwa \"{{report}}\" imeambatishwa (safu {{rows}}).\n\nKipindi: {{period}}\nImetolewa: {{generated_at}}\n\n{{product}}"),
        "password_reset": ("Weka upya nenosiri lako la {{product}}", "Habari {{name}},\n\nMtu ameomba kuweka upya nenosiri la {{username}}. Kama ni wewe, fungua kiungo hiki ndani ya dakika {{expires_minutes}}:\n\n{{link}}\n\nKama si wewe, puuza barua pepe hii: nenosiri lako halitabadilika.\n\n{{product}}"),
        "missed_call": ("Simu uliyokosa kutoka {{caller}}", "Habari {{name}},\n\nUmekosa simu kwenye kiendelezi {{extension}}.\n\nKutoka: {{caller}}\nLini: {{missed_at}}\nKwa nini: {{reason}}\n\n{{product}}"),
    },
    "am": {
        "alert": ("[{{severity}}] {{title}}", "{{title}}\n\nክብደት፦ {{severity}}\nየተነሳበት ጊዜ፦ {{raised_at}}\n\n{{details}}\n\nክፈት፦ {{link}}\n\n{{product}}"),
        "report": ("{{report}} ({{generated_at}})", "የታቀደው ሪፖርትዎ \"{{report}}\" ተያይዟል ({{rows}} ረድፎች)።\n\nጊዜ፦ {{period}}\nየተዘጋጀበት፦ {{generated_at}}\n\n{{product}}"),
        "password_reset": ("የ{{product}} የይለፍ ቃልዎን ይቀይሩ", "ሰላም {{name}}፣\n\nአንድ ሰው የ{{username}} የይለፍ ቃል እንዲቀየር ጠይቋል። እርስዎ ከሆኑ በ{{expires_minutes}} ደቂቃ ውስጥ ይህን ሊንክ ይክፈቱ፦\n\n{{link}}\n\nእርስዎ ካልሆኑ ይህን ኢሜይል ችላ ይበሉ፤ የይለፍ ቃልዎ አይቀየርም።\n\n{{product}}"),
        "missed_call": ("ከ{{caller}} ያመለጠ ጥሪ", "ሰላም {{name}}፣\n\nበቅጥያ {{extension}} ላይ ጥሪ አምልጦዎታል።\n\nከ፦ {{caller}}\nመቼ፦ {{missed_at}}\nምክንያት፦ {{reason}}\n\n{{product}}"),
    },
}
