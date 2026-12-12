test: test_lanecore
	./test_lanecore
test_lanecore: test_lanecore.cpp ../lib/lanecore/src/lanecore.cpp ../lib/lanecore/src/lanecore.h
	g++ -O2 -Wall -o $@ test_lanecore.cpp ../lib/lanecore/src/lanecore.cpp
clean:
	rm -f test_lanecore
