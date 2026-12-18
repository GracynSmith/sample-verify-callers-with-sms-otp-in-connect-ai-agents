# Contributing Guidelines

Thank you for your interest in contributing to this sample. Whether it is a bug report, a new feature, a correction, or an
additional test, we welcome your help.

Please read this document before you submit an issue or a pull request, so we have the information we need to respond quickly.

## Reporting bugs and requesting features

Use the GitHub issue tracker. Before you open an issue, check the existing open and recently closed issues. When you report a
bug, include as much of this as you can:

* A reproducible test case or series of steps
* The version of the code you are using (the commit or release)
* The AWS Region, whether you deployed with a Deployment suffix, and the stack parameters that matter (the converter and the photo panel switches)
* Any changes you made that are relevant, and the relevant lines from the CloudFormation Events tab or the Lambda log groups
* Do not include account IDs, phone numbers, or customer data

## Contributing via pull requests

1. You are working against the latest source on the *main* branch.
2. You check the existing open and recently merged pull requests to make sure someone else has not addressed the problem.
3. You open an issue first to discuss any significant work.

To send a pull request:

1. Fork the repository.
2. Make your change, focused on the code you are fixing. Reformatting unrelated files makes your change hard to review.
3. Run the tests in `tests/` (see the README) and make sure they pass.
4. Commit with a clear message, and send the pull request. Answer any questions the automated checks or the reviewers ask.

GitHub's documents on [forking a repository](https://help.github.com/articles/fork-a-repo/) and
[creating a pull request](https://help.github.com/articles/creating-a-pull-request/) explain the steps.

## Finding contributions to work on

Look at the existing issues, especially those labelled `help wanted`.

## Code of Conduct

This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
For more information see the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact
opensource-codeofconduct@amazon.com with any additional questions or comments.

## Security issue notifications

If you discover a potential security issue in this project, notify AWS/Amazon Security via the
[vulnerability reporting page](http://aws.amazon.com/security/vulnerability-reporting/). Please do **not** create a public GitHub issue.

## Licensing

This project's code is licensed under MIT-0 (see `LICENSE`). We will ask you to confirm the licensing of your contribution.
