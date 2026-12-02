.PHONY: build install test package clean

build:
	./build.sh build

install:
	./build.sh install

test:
	./build.sh test

package:
	./build.sh package

clean:
	./build.sh clean
