# Security policy

OCRmyPDF is maintained by one person in their spare time. This policy is meant
to be realistic about that. Please read it all before you report anything.

This page is about reporting vulnerabilities in OCRmyPDF. For advice on
handling untrusted PDFs and deploying OCRmyPDF safely, see
[PDF security](https://ocrmypdf.readthedocs.io/en/latest/pdfsecurity.html)
in the documentation.

**The short version:** unless you have found a real privilege escalation,
where a PDF or another input lets an attacker do something they could not
already do, report it as an ordinary
[GitHub issue](https://github.com/ocrmypdf/OCRmyPDF/issues). That is the
fastest way to get it fixed.

## Supported versions

Only the latest release is supported. Security fixes go into `main` and ship
in the next release, and the Docker images are rebuilt for that release. We do
not backport fixes to older releases.

## Threat model

OCRmyPDF is written in Python and has no C or C++ code of its own. It does
pass untrusted, possibly attacker-controlled, PDFs and images to libraries
and programs that are written in C or C++:
[pikepdf](https://github.com/pikepdf/pikepdf) and libqpdf, Ghostscript,
PDFium (through pypdfium2), Tesseract and Leptonica, Pillow, and, if you use
the features that need them, jbig2enc, pngquant, unpaper and RapidOCR. Most
memory-safety bugs that OCRmyPDF can reach live in one of these.

Everything in
[pikepdf's security policy](https://github.com/pikepdf/pikepdf/blob/main/.github/SECURITY.md)
applies to OCRmyPDF too, because every input passes through pikepdf first.
In addition:

- **OCRmyPDF does not remove active content.** JavaScript, actions, forms
  and attachments may survive into the output. Producing PDF/A or using
  `--force-ocr` can remove some of them along the way, but OCRmyPDF is not
  a sanitizer and does not promise to remove anything.
- **Run it in a separate process with limits.** For any production
  deployment, call OCRmyPDF through a subprocess wrapper, and give that
  wrapper memory, CPU and time limits. A small, hostile PDF can cause very
  high memory use, CPU use or temporary storage. Treat a crash or timeout
  as a sign that the input is hostile.
- **Take away what it doesn't need.** The subprocess needs to read its input
  and to write its output and temporary directory. It can give up the
  network and the rest of the disk. Some plugins, such as RapidOCR, download
  model weights the first time they run. Download them in advance, then cut
  off the network.
- **Options are code.** `--plugin` runs arbitrary Python, and other options
  name files to read or write. Never pass options from an untrusted user to
  OCRmyPDF without checking them against a list of options you allow.
- **`examples/` is demonstrative.** The scripts there are examples, not
  production code. The web service has no authentication and no
  denial-of-service protection. The folder watcher, `ocrmypdf.watcher`, is
  supported: it checks its configuration at startup and refuses to run with
  settings known to be unsafe. A way past those checks is in scope.

## What to report privately, and what to report publicly

**Report publicly** as a normal
[GitHub issue](https://github.com/ocrmypdf/OCRmyPDF/issues), and attach the
PDF if you can:

- crashes, hangs, high memory or CPU use, or other denial of service from a
  malformed or hostile PDF;
- errors from Ghostscript, Tesseract or another program OCRmyPDF runs;
- anything you are unsure about that is not a privilege escalation.

**Report privately** through
[GitHub private vulnerability reporting](https://github.com/ocrmypdf/OCRmyPDF/security/advisories/new):

- a PDF or image that makes OCRmyPDF run code, or read or write files
  outside its input, output and temporary files;
- a way to make OCRmyPDF run Ghostscript without `-dSAFER`, or to otherwise
  undo a safeguard that OCRmyPDF applies;
- a way past the folder watcher's configuration checks;
- anything else in OCRmyPDF that lets an attacker do something they could
  not already do, under the threat model above.

Do not send sensitive vulnerability details in a public issue, a discussion
or email.

### Bugs in dependencies

Please report those to the project that owns the code:

- pikepdf: [pikepdf/pikepdf](https://github.com/pikepdf/pikepdf/security)
- libqpdf: [qpdf/qpdf](https://github.com/qpdf/qpdf/security)
- Ghostscript, including `-dSAFER` escapes:
  [Artifex's bug tracker](https://bugs.ghostscript.com/)
- PDFium: [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) or
  [PDFium](https://pdfium.googlesource.com/pdfium/)
- Tesseract: [tesseract-ocr/tesseract](https://github.com/tesseract-ocr/tesseract)
- image decoding: [Pillow](https://github.com/python-pillow/Pillow/security)

If you are not sure where the bug is, report it to us and we will help route
it.

## Before you report

Please read these two short pieces first:

- [It rather involved being on the other side of this airtight hatchway](https://devblogs.microsoft.com/oldnewthing/20060508-22/?p=31283)
- [Vulnerability brocards](https://vulnbrocards.com/brocards/)

The following are **not** vulnerabilities in OCRmyPDF:

- behaviour this policy or our documentation already describes, such as
  denial of service from hostile input, or active content surviving in the
  output;
- an attack that needs the attacker to already control OCRmyPDF's options
  or plugins, your Python code, your environment or your configuration
  files;
- missing authentication, rate limiting or hardening in the example scripts
  in `examples/` or the maintainer tools in `scripts/`;
- the limits that the folder watcher documents itself (races between a check
  and a file being opened, and hardlinks);
- output from a container image scanner listing packages in our Docker
  images, unless you have shown the package can be reached through OCRmyPDF;
- output from a scanner, fuzzer or AI tool that you have not confirmed and
  understood yourself.

A good report includes:

- a short description of the problem and why it matters under our threat
  model;
- a minimal reproducer (a PDF and the command line or a few lines of
  Python), tested against the latest release or `main`;
- one report per distinct defect.

## What to expect

This is best effort. There is no service-level agreement. We aim to
acknowledge private reports within two weeks. Confirmed vulnerabilities are
fixed on `main`, released, and published as a GitHub security advisory, with
a CVE where appropriate and credit to the reporter if they want it. Reports
that do not describe a security issue may be closed with a short reply or
moved to a public issue.
