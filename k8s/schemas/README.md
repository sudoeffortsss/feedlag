# What Kubernetes says about each kind of file

Ten files out of the folder `v1.37.4-standalone-strict` of
[yannh/kubernetes-json-schema](https://github.com/yannh/kubernetes-json-schema), unchanged. That
project makes them from the description that Kubernetes gives of itself. `k8s/test_k8s.py` compares
feedlag's own files with them, with the help of kubeconform.

They are here because kubeconform would fetch them again on every new machine, and now and then the
server turns GitHub's own machines away.

They come under the Apache License 2.0. [LICENSE](LICENSE) is the one of that project, and
[LICENSE-2.0.txt](LICENSE-2.0.txt) the text that it points to.

A kind that is missing here is an error. For a new version of Kubernetes, get all of them again and
change the version in the test:

```sh
new=v1.38.0-standalone-strict from=https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master
for file in k8s/schemas/v1.37.4-standalone-strict/*; do
  curl -fsS --create-dirs --output-dir "k8s/schemas/$new" -O "$from/$new/${file##*/}"
done
```
