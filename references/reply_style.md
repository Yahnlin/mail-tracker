# 企业商务邮件写作规范（Reply Style Guide）

撰写或修订本地 `.md` 草稿时遵循本规范，确保推送到 IMAP 草稿箱后在 Outlook / 网页端 / 手机端呈现专业、清晰、易拍板的商务风格。

---

## 1. 核心原则

1. **结论与诉求前置**：首段直接说明来意、核心结论或需要对方配合的事项，避免冗长寒暄。
2. **明确节点与责任**：涉及报价、资料提交或审批时，写清**具体日期、时间点（含时区）与交付物清单**。
3. **语种一致**：对方来信为英文则英文回复，中文则中文回复；面向跨国 EPC/业主项目部时，专业术语可加英文括号标注（如“质保资料（QA/QC Dossier）”）。
4. **一封邮件聚焦一个主题**：若回复中新增了无关事项，建议另起新邮件草稿，便于后续自动归档追踪。

---

## 2. 中英文称呼与落款速查

| 场景 | 中文称呼 | 中文落款（正文结尾，签名档自动附在下方） | 英文称呼 | 英文落款 |
|---|---|---|---|---|
| 业主 / EPC / 监理（正式） | 尊敬的王总 / 李经理： | 此致 敬礼 / 顺祝商祺 | Dear Mr. Smith, / Dear Eng. Ahmed, | Best regards, / Kind regards, |
| 供应商 / 外部合作方 | 张经理，您好： / Ahmed 你好， | 祝好， / 谢谢配合！ | Dear Ahmed, / Hi Sarah, | Best regards, / Thanks & regards, |
| 多人 / 项目部群发 | 各位领导、同事，大家好： | 谢谢！ | Dear All, / Dear Team, | Best regards, |
| 内部平级同事 | 李工，你好： | 辛苦了，谢谢！ | Hi Li, | Thanks, |

> 若草稿 Frontmatter 已配置 `signature: zh` 或 `signature: en`，`push-draft` 会在对应签名模板（`templates/signature_zh.md` / `signature_en.md`）存在时自动插入签名内容（若模板文件缺失，仅输出警告而不会中断报错），正文中无需重复手写完整职务、电话与地址。如需自动内联公司 Logo，需同时满足 `format: html` 并在签名模板中包含图片引用（如 `![logo](../assets/company_logo.png)`）。

---

## 3. 采购与商务高频模板

### 3.1 询价函（RFQ）

**中文版**
```markdown
张经理，您好：

我司项目现需采购以下材料，烦请贵司于 **12月28日（周一）17:00 前** 提供正式报价单（盖章 PDF 或 Excel 均可），并注明税率、运费、付款条件及最短交货周期。

| 序号 | 材料名称与规格 | 预估数量 | 送货地点 | 备注 |
|---|---|---|---|---|
| 1 | C20 商品混凝土 | 1,200 m³ | 项目东区现场 | 请分列泵车费用 |
| 2 | 5-20mm 级配碎石 | 800 吨 | 项目东区现场 | 需附出厂合格证 |

如有技术疑问请随时回复邮件确认。谢谢配合！
```

**English Version**
```markdown
Dear Ahmed,

We would like to request your formal quotation for the materials listed below. Kindly submit your commercial offer by **Monday, 28 Dec, 17:00 (GST)**, including unit rates, delivery charges, VAT, payment terms, and lead time.

| No. | Item & Specification | Est. Qty | Delivery Location | Remarks |
|---|---|---|---|---|
| 1 | Ready-Mix Concrete C20 | 1,200 m³ | Site East Gate | Quote pump charges separately |
| 2 | Crushed Aggregate 5–20 mm | 800 MT | Site East Gate | Mill test certificate required |

Please let us know if any further clarification is needed.

Best regards,
```

### 3.2 报价澄清与商务核对（Clarification / Follow-up）

```markdown
Ahmed 你好，

贵司 12 月 24 日的报价已收到，感谢快速响应。为推进内部评审，请补充确认以下 3 项：

1. **泵车费用**：335/m³ 是否包含泵车及等待台班费？若单列，请提供计费标准。
2. **下单响应时间**：提前 24 小时书面下单能否保证按时连续供应？
3. **价格有效期与付款条款**：报价有效期是否可维持至 2027 年 1 月底，并接受月结 30 天？

盼请于 **明日 12:00 前** 邮件确认，以便我们尽快定标。谢谢！
```

### 3.3 超期催办（Overdue Chase）

- **首次温和催办（超期 2–3 天）**：
  > Dear Ahmed,
  > Following up on our RFQ sent on 20 Dec regarding C20 Concrete supply. Could you please advise when we may expect your quotation? We are finalizing our bid comparison this week and would appreciate receiving your offer by **tomorrow 14:00**.
- **二次明确节点催办（超期 4 天以上）**：
  > 张经理，您好：
  > 就 12 月 20 日发出的 C20 混凝土询价再次跟进。该项目比价将于 **本周五 12:00** 截止，如贵司有意参与本次供货，烦请务必于截止前提交报价；若暂无法安排，也请邮件告知一声，谢谢理解与配合！

---

## 4. EPC / 业主 / 监理正式沟通语气

- **客观留痕**：引用文件编号、会议纪要日期或规范条款（如“参照 12 月 18 日质量专题会纪要第 3 条” / “Further to Submittal No. SUB-QA-042”）。
- **中性不情绪化**：面对延期或分歧时陈述事实与影响路径，避免指责措辞；用“为确保关键路径节点不受影响，建议……”替代“贵方一再拖延”。
- **结构化行动项**：涉及多方协同的问题，用表格写清 `事项 / 责任方 / 目标完成日期 / 当前状态`。

---

## 5. Markdown 与 HTML 邮件排版规范

`push-draft` 会将 Markdown 渲染为内联 CSS HTML 邮件，为保证在 Outlook 桌面端及移动端清晰易读，请遵守：

1. **表格克制列数**：控制在 **3–5 列**，列头简短明确；金额与数量统一附带单位与币种（如 `AED 335/m³`、`1,200 m³`）。
2. **善用列表与加粗**：超过 2 个问题或诉求时使用编号列表（`1.` `2.` `3.`），将**截止时间、金额、关键结论**加粗，方便收件人扫读。
3. **段落留白**：每段不超过 3–4 行，段间空一行，避免大段密文。
4. **内联图片与附件**：正文插图使用标准 Markdown `![说明](本地绝对路径)`，正文中提及附件时写明文件名（如“详见附件 `C20_Spec_Rev2.pdf`”），且确认 Frontmatter `attachments` 列表已准确填入对应路径。
5. **保护原始引用**：回复或转发草稿中，仅在正文区域撰写新内容，不要删除 Frontmatter 中的 `quote_html` / `quote_assets_dir`，以完整保留原邮件排版与历史截图。
