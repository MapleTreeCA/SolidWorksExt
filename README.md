# SolidWorksExt

An experimental project: use AI Agents to simplify creating product models in SolidWorks, share model results with customers, and provide an efficient, simple way for customers to refine product design.

---

## Purpose

- **AI-driven modeling**: AI Agents generate or assist in generating SolidWorks macro scripts from images or requirements, reducing manual modeling and repetitive work.
- **Sharing results**: Present product models (e.g. eDrawings, STL, images) to customers via web or other means for review and approval.
- **Customer-in-the-loop design**: Adjust dimensions and other parameters through a web config page, integrated with DriveWorks Solo, so customers can refine product design within a controlled scope and improve collaboration.

---

## Architecture


| Module                            | Description                                                                                                                                                                                                                              |
| --------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **SolidWorks + DriveWorks Solo**  | SolidWorks runs in a local Windows environment; DriveWorks Solo manages specifications and driven dimensions. A web bridge service reads/writes project files (e.g. `.driveprojx`) for parameter sync and directory management.          |
| **AI Agent macro scripts**        | From product images or descriptions, AI generates or refines VBA macros (`.swb`) that create parametric models in SolidWorks, with DRIVING dimensions that DriveWorks can capture and drive.                                             |
| **Dimension and spec extraction** | Extract product dimensions (length, width, height, thickness, etc.) from uploaded images or documents and write them as default specs into DriveWorks projects or macro constants, supporting a “image → model, specs → drive” workflow. |


End-to-end flow: **Upload source image → Generate/select macro and DriveWorks project → Sync to SolidWorks (VM) → Customer adjusts parameters on the web → Sync to DriveWorks → Finish/publish results in SolidWorks and share**.

---

## Limitations and future directions

- **Automation level**: The current setup relies on local SolidWorks + DriveWorks Solo; steps like Finish and Publish are mostly manual or semi-automated. **DriveWorks Pro** or similar paid capabilities can provide higher-level APIs for automatic Finish, publish, and product/version management to improve end-to-end automation.
- **Data and model security**: Using public LLMs to generate macros or parse images carries data leakage risk. Training or fine-tuning a **~16B dedicated model** and running “image → macro” and “image → dimensions” inference on-premises or in a private cloud can protect product-line data and IP.
- **Web and multi-project**: The web UI is currently centered on a single/current project; multi-project product model management, permissions, and auditing can be extended further.

---



